// Remove a guide, and everything in MongoDB that refers to it, in mongosh. Set
// `guideId` and `mode` first, in the same `--eval`:
//
//   mongosh --quiet --eval "const guideId = \"<id>\", mode = \"plan\"; $(cat remove_guide.js)"
//
// `plan` prints what `remove` would remove, and removes nothing. `remove` removes it.
// Each prints one line of JSON. Neither touches the guide's files or its search index:
// `remove_guide.sh` does those with the version ids and folders `plan` gives.
//
// A guide the hub does not have (no `documents` record) is reported as not found,
// and nothing is removed. The record goes last, so a run that stops part way can
// be run again.

const guide = UUID(guideId);

const byGuide = { documentId: guide };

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

function remove() {
  const removed = counts();
  db.users.updateMany({ "pins.documentId": guide }, { $pull: { pins: byGuide } });
  db.users.updateMany(
    { "recentlyOpened.documentId": guide },
    { $pull: { recentlyOpened: byGuide } },
  );
  db.users.updateMany(
    { "cases.bookmarks.documentId": guide },
    { $pull: { "cases.$[].bookmarks": byGuide } },
  );
  db.link_choices.deleteMany({ guideId: guide });
  db.guide_links.deleteOne({ _id: guide });
  db.document_versions.deleteMany(byGuide);
  removed.guides = db.documents.deleteOne({ _id: guide }).deletedCount;
  return { found: true, guideId, removed };
}

const actions = { plan, remove };

if (!(mode in actions)) {
  throw new Error(`mode must be "plan" or "remove", not "${mode}"`);
}

const found = db.documents.countDocuments({ _id: guide }) > 0;

print(JSON.stringify(found ? actions[mode]() : { found: false, guideId }));
