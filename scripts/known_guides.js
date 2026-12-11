// Which of the canonical SharePoint links in `links` the hub already has a guide
// for, and which guide, in mongosh. Set `links` first, in the same `--eval`:
//
//   mongosh --quiet --eval "const links = [\"<canonical link>\"]; $(cat known_guides.js)"
//
// A guide is known by the source link of any of its versions, as the hub knows it.
// A version whose guide is not recorded names nothing. Prints one line of JSON: each
// known link, with the ID of its guide.

const held = db.document_versions
  .find({ "sourceLink.canonicalLink": { $in: links } }, { documentId: 1, sourceLink: 1 })
  .toArray();

const guides = new Set(
  db.documents
    .find({ _id: { $in: held.map((version) => version.documentId) } }, { _id: 1 })
    .toArray()
    .map((guide) => guide._id.toUUID().toHexString(true)),
);

const known = {};
for (const version of held) {
  const guide = version.documentId.toUUID().toHexString(true);
  if (guides.has(guide)) {
    known[version.sourceLink.canonicalLink] = guide;
  }
}

print(JSON.stringify(known));
