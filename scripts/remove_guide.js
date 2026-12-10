// Remove a guide, and everything in MongoDB that refers to it, in mongosh. Set
// `guideId` and `mode` first, in the same `--eval`:
//
//   mongosh --quiet --eval "const guideId = \"<id>\", mode = \"plan\"; $(cat remove_guide.js)"
//
// `plan` prints what `remove` would remove, and removes nothing. `remove` removes it.
// Given `planned`, the version ids `plan` gave, `remove` removes nothing if the guide's
// versions have changed since, and says so. Each prints one line of JSON. Neither
// touches the guide's files or its search index: `remove_guide.sh` does those with the
// version ids and folders `plan` gives.
//
// A guide the hub does not have (no `documents` record) is reported as not found,
// and nothing is removed. The record goes last, so a run that stops part way can
// be run again.

const guide = UUID(guideId);

const byGuide = { documentId: guide };
const staged = { document_id: guide };
const expected = typeof planned === "undefined" ? null : planned;

function text(uuid) {
  return uuid.toUUID().toHexString(true);
}

function entriesOf(pipeline) {
  const [counted] = db.users.aggregate([...pipeline, { $count: "n" }]).toArray();
  return counted ? counted.n : 0;
}

function counts() {
  return {
    versions: db.document_versions.countDocuments(byGuide),
    guideLinks: db.guide_links.countDocuments({ _id: guide }),
    linkChoices: db.link_choices.countDocuments({ guideId: guide }),
    staging: db.document_staging.countDocuments(staged),
    pins: entriesOf([{ $unwind: "$pins" }, { $match: { "pins.documentId": guide } }]),
    bookmarks: entriesOf([
      { $unwind: "$cases" },
      { $unwind: "$cases.bookmarks" },
      { $match: { "cases.bookmarks.documentId": guide } },
    ]),
    recentlyOpened: entriesOf([
      { $unwind: "$recentlyOpened" },
      { $match: { "recentlyOpened.documentId": guide } },
    ]),
  };
}

// The guide's folder in each bucket its versions are in: only ever the folder named
// by the guide's own id, whatever a content URL holds.
function folders(versions) {
  const buckets = versions.map((version) => version.contentUrl.split("/")[2]);
  return [...new Set(buckets)].sort().map((bucket) => `s3://${bucket}/${guideId}/`);
}

function versionIds() {
  const versions = db.document_versions.find(byGuide, { _id: 1 }).toArray();
  return versions.map((version) => text(version._id)).sort();
}

function plan() {
  const versions = db.document_versions.find(byGuide).sort({ createdAt: -1 }).toArray();
  return {
    found: true,
    guideId,
    title: versions.length ? versions[0].title : null,
    versionIds: versions.map((version) => text(version._id)).sort(),
    folders: folders(versions),
    counts: counts(),
  };
}

function removeUsersReferences() {
  db.users.updateMany({ "pins.documentId": guide }, { $pull: { pins: byGuide } });
  db.users.updateMany(
    { "recentlyOpened.documentId": guide },
    { $pull: { recentlyOpened: byGuide } },
  );
  db.users.updateMany(
    { "cases.bookmarks.documentId": guide },
    { $pull: { "cases.$[].bookmarks": byGuide } },
  );
}

function remove() {
  const changed = JSON.stringify(versionIds()) !== JSON.stringify([...(expected ?? [])].sort());
  if (expected !== null && changed) {
    return { found: true, guideId, changed: true };
  }
  const removed = counts();
  removeUsersReferences();
  db.link_choices.deleteMany({ guideId: guide });
  db.document_staging.deleteMany(staged);
  db.guide_links.deleteOne({ _id: guide });
  db.document_versions.deleteMany(byGuide);
  removed.guides = db.documents.deleteOne({ _id: guide }).deletedCount;
  // A user may have pinned, bookmarked or opened the guide meanwhile. The API takes
  // no more of those now the guide is gone, so a second pass leaves none.
  removeUsersReferences();
  return { found: true, guideId, removed };
}

const actions = { plan, remove };

if (!(mode in actions)) {
  throw new Error(`mode must be "plan" or "remove", not "${mode}"`);
}

const found = db.documents.countDocuments({ _id: guide }) > 0;

print(JSON.stringify(found ? actions[mode]() : { found: false, guideId }));
