"""The links to SharePoint Word documents and folders in each guide's latest version,
one record per guide in `guide_links`, so the guides that link to a document or a
folder can be found by its canonical link.

Only a link that `link_targets` finds names a document or a folder for certain is kept
(`KEPT`): a named Word document, a document by its SharePoint Document ID, or a folder.
Any other link cannot be matched to its target for certain.

A guide's record is replaced whole, in one write, so a reader never sees two versions'
links, and two saves cannot each remove the other's. It holds the links of the version
saved last by time, which is the guide's latest (`conversion._saved_at`): a version
saved earlier changes nothing, whenever it is kept. A guide whose latest version has no
such links has a record with none, so that no earlier version can put its links back.

**Derived data.** Everything here is read from the version's Markdown and can be read
again. Each record says which reading of the Markdown made it (`READING`); at startup,
each guide whose record is of an earlier reading, or that has none, is read again
(`refresh_out_of_date`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import unicodedata
from typing import TYPE_CHECKING, Any

import pymongo.errors

from app.common import mongo_timeouts
from app.guidance import ids, link_targets, models, reading, records, section_ids
from app.guidance.documents import store

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pymongo.asynchronous.database

logger = logging.getLogger(__name__)

GUIDE_LINKS = "guide_links"

# The reading of a guide's Markdown that its record holds. Raise it when what is read
# changes, so that the records kept before are read again: 2 keeps folder links too.
READING = 2

_VERSION_ID = "versionId"
_SAVED_AT = "savedAt"
_LINKS = "links"
_READING = "reading"
_CANONICAL_LINK = "canonicalLink"

KEPT = (*link_targets.NAMING_A_DOCUMENT, link_targets.Kind.FOLDER)

# Every dash a link's words may hold, as the hyphen they are read as.
_DASHES = str.maketrans(
    dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-")
)
_DOCX = ".docx"


@dataclasses.dataclass(frozen=True)
class GuideLink:
    """One link to a document or a folder in a guide's latest version: where it is
    (its place among all the guide's links; its section's id, None before the first
    section, and its order there), its words, the link as written, its canonical link
    and the file or folder it names, None for a Document ID link that names none; and
    the address of the first picture it holds, if any."""

    guide_id: ids.DocumentId
    version_id: ids.VersionId
    position: int
    section_id: ids.SectionId | None
    order: int
    text: str
    source_link: str
    canonical_link: str
    file_name: str | None
    picture: str | None = None

    @property
    def id(self) -> str:
        return link_id(self.version_id, self.position)

    @property
    def kind(self) -> link_targets.Kind:
        return link_targets.target_of(self.source_link).kind

    def to_entry(self) -> dict[str, Any]:
        """The link in its guide's record, which holds its guide and version."""
        return {
            "position": self.position,
            "sectionId": self.section_id,
            "order": self.order,
            "text": self.text,
            "sourceLink": self.source_link,
            _CANONICAL_LINK: self.canonical_link,
            "fileName": self.file_name,
            "picture": self.picture,
        }

    @classmethod
    def from_entry(
        cls, record: Mapping[str, Any], entry: Mapping[str, Any]
    ) -> GuideLink:
        return cls(
            guide_id=record["_id"],
            version_id=record[_VERSION_ID],
            position=entry["position"],
            section_id=entry["sectionId"],
            order=entry["order"],
            text=entry["text"],
            source_link=entry["sourceLink"],
            canonical_link=entry[_CANONICAL_LINK],
            file_name=entry["fileName"],
            # A record kept before pictures were read holds none.
            picture=entry.get("picture"),
        )


def links_in(
    version: models.Version,
    markdown: str,
    sections: Mapping[str, ids.SectionId],
) -> list[GuideLink]:
    """The version's links that name a document or a folder, in order, each in its section, whose
    id `sections` gives by its anchor."""
    found: list[GuideLink] = []
    for position, link in enumerate(reading.links_of(markdown), start=1):
        target = link_targets.target_of(link.destination)
        if target.kind not in KEPT:
            continue
        found.append(
            GuideLink(
                guide_id=version.document_id,
                version_id=version.id,
                position=position,
                section_id=None if link.section is None else sections.get(link.section),
                order=link.order,
                text=link.text,
                source_link=link.destination,
                canonical_link=str(target.canonical_link),
                file_name=target.file_name,
                picture=link.picture,
            )
        )
    return found


async def ensure_indexes(
    database: pymongo.asynchronous.database.AsyncDatabase,
) -> None:
    """The index the guides that link to a canonical link are found by: an entry for
    each guide and each canonical link in it."""
    await database[GUIDE_LINKS].create_index([(f"{_LINKS}.{_CANONICAL_LINK}", 1)])


def link_id(version_id: ids.VersionId, position: int) -> str:
    """A link's id: its version and its place among the version's links, so that a
    page opened on an earlier version finds no link rather than another one."""
    return f"{version_id}.{position}"


@mongo_timeouts.mongo(mongo_timeouts.STANDARD)
async def keep(
    database: pymongo.asynchronous.database.AsyncDatabase,
    version: models.Version,
    markdown: str,
) -> None:
    """Make the guide's links those of `version`, read from its Markdown, unless a
    version saved later is kept already."""
    collection = database[GUIDE_LINKS]
    links = links_in(version, markdown, await _section_ids(database, version, markdown))
    record = {
        "_id": version.document_id,
        _VERSION_ID: version.id,
        _SAVED_AT: version.created_at,
        _READING: READING,
        _LINKS: [link.to_entry() for link in links],
    }
    no_later = {"_id": version.document_id, _SAVED_AT: {"$lte": version.created_at}}
    try:
        await collection.replace_one(no_later, record, upsert=True)
    except pymongo.errors.DuplicateKeyError:
        # The guide has a record the filter did not match: a later version's, or one
        # written since the filter was read. Replace it only if it is no later.
        await collection.replace_one(no_later, record)


async def keep_stored(
    database: pymongo.asynchronous.database.AsyncDatabase,
    version: models.Version,
    s3_client: Any,
) -> None:
    """`keep`, with the version's Markdown read from where it is stored.

    Raises:
        section_ids.ContentMissingError: if nothing is stored there.
    """
    stored = await asyncio.to_thread(
        store.read, version.content_url, s3_client=s3_client
    )
    if stored is None:
        message = f"No content at {version.content_url}, so its links cannot be kept"
        raise section_ids.ContentMissingError(message)
    await keep(database, version, stored.decode("utf-8"))


async def refresh_out_of_date(
    database: pymongo.asynchronous.database.AsyncDatabase, s3_client: Any
) -> None:
    """Keep again the links of each guide whose record is of an earlier reading, or
    that has none, from its latest version's stored content. Safe on more than one
    instance at once, as `keep` never replaces a later version's record. A guide whose
    links cannot be kept is logged and passed over."""
    current = database[GUIDE_LINKS].find({_READING: READING}, {"_id": 1})
    up_to_date = {record["_id"] async for record in current}
    refreshed = 0
    for _, version in await records.every_latest_version(database):
        if version.document_id in up_to_date:
            continue
        try:
            await keep_stored(database, version, s3_client)
        except Exception:
            logger.exception(
                "Could not keep the links of guide %s", version.document_id
            )
        else:
            refreshed += 1
    logger.info("Kept again the links of %d guides", refreshed)


async def _section_ids(
    database: pymongo.asynchronous.database.AsyncDatabase,
    version: models.Version,
    markdown: str,
) -> Mapping[str, ids.SectionId]:
    """The version's section ids by anchor: those it keeps, or, for a guide's first
    version, which keeps none until they are asked for, given now."""
    if version.sections is not None:
        return {anchor: given.id for anchor, given in version.sections.items()}
    return await section_ids.of_content(database, version.id, markdown)


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def links_of(
    database: pymongo.asynchronous.database.AsyncDatabase,
    guide_id: ids.DocumentId,
) -> list[GuideLink]:
    """A guide's links, in the order they are in the guide; none for a guide whose
    links were never kept."""
    record = await database[GUIDE_LINKS].find_one({"_id": guide_id})
    if record is None:
        return []
    return [GuideLink.from_entry(record, entry) for entry in record[_LINKS]]


async def find(
    database: pymongo.asynchronous.database.AsyncDatabase,
    guide_id: ids.DocumentId,
    link_id: str,
) -> GuideLink | None:
    """The guide's link `link_id`, in its latest version; None where it has none."""
    for link in await links_of(database, guide_id):
        if link.id == link_id:
            return link
    return None


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def guides_linking_to(
    database: pymongo.asynchronous.database.AsyncDatabase,
    canonical_link: str,
) -> list[ids.DocumentId]:
    """The guides whose latest version links to `canonical_link`, each once, in id
    order: found through the index on it, so the time does not grow with the number of
    guides. Put in order here, as a sort in the query could read every guide instead."""
    cursor = database[GUIDE_LINKS].find(
        {f"{_LINKS}.{_CANONICAL_LINK}": canonical_link}, {"_id": 1}
    )
    return sorted([record["_id"] async for record in cursor])


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def links_to(
    database: pymongo.asynchronous.database.AsyncDatabase,
    canonical_link: str,
) -> list[GuideLink]:
    """Every link to `canonical_link` in the guides' latest versions, found through
    the index on it."""
    cursor = database[GUIDE_LINKS].find({f"{_LINKS}.{_CANONICAL_LINK}": canonical_link})
    return [
        GuideLink.from_entry(record, entry)
        async for record in cursor
        for entry in record[_LINKS]
        if entry[_CANONICAL_LINK] == canonical_link
    ]


async def alike(
    database: pymongo.asynchronous.database.AsyncDatabase, link: GuideLink
) -> list[GuideLink]:
    """Every link, in the guides' latest versions, that a choice for `link` reaches: each
    link to its document; for a folder, which holds many documents, each link to it
    whose words, evened out, are its own, as the words name the document meant: for a
    link with no words, the picture it holds."""
    found = await links_to(database, link.canonical_link)
    meaning = meaning_of(link.kind, link.text, link.picture)
    return [
        each
        for each in found
        if meaning_of(each.kind, each.text, each.picture) == meaning
    ]


def meaning_of(kind: link_targets.Kind, text: str, picture: str | None) -> str | None:
    """What says which document in a folder a link means: its evened words, or, where
    it has none, the address of the picture it holds; None for a link to a document,
    which means that document."""
    if kind is not link_targets.Kind.FOLDER:
        return None
    return evened_words(text) or picture


def evened_words(text: str) -> str:
    """A link's words, the same for two links that differ only in case, spacing, the
    kind of dash, punctuation at either end, or a `.docx` ending."""
    words = " ".join(text.translate(_DASHES).casefold().split())
    return _trimmed(_trimmed(words).removesuffix(_DOCX))


def _trimmed(words: str) -> str:
    """`words` without the punctuation and spaces at either end."""
    start, end = 0, len(words)
    while start < end and _is_trimmed(words[start]):
        start += 1
    while end > start and _is_trimmed(words[end - 1]):
        end -= 1
    return words[start:end]


def _is_trimmed(character: str) -> bool:
    return character.isspace() or unicodedata.category(character).startswith("P")
