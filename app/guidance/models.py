"""What the guidance service works with: plain values, with no HTTP in them.

`schemas` converts these to and from what goes over the wire, and each model converts
itself to and from the record Mongo stores - `to_document` and `from_document` - so
the names a record is stored under are written down once, here.

A document's source and a version's creator are held flat, as fields of the model,
and nested only as stored: they are values from somewhere else (cdp-uploader, the
auth provider) with no behaviour of their own here.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Mapping
from typing import Any

from app.guidance import ids, source_links

# The document a version belongs to: the many end of the one-to-many.
DOCUMENT_ID = "documentId"

# The version a later version was matched with, when it was made: the guide's latest.
FOLLOWS = "follows"

# Where a version keeps its sections' ids, in its order: `{anchor, id, heading}` each,
# the heading kept by a version written with them (every one after a guide's first).
SECTION_IDS = "sectionIds"

FILTERABLE_METADATA = ("schemes", "systems", "audience", "guidanceType")

# The words a guide specific to no scheme is stored with among its schemes. Such a
# guide has no scheme: its details are read with the words left out.
NOT_SCHEME_SPECIFIC = "Not scheme-specific"

# The scheme year of every guide stored before guides recorded one: the only one
# there has been.
FIRST_SCHEME_YEAR = 2026


def details_as_now(details: dict[str, Any]) -> dict[str, Any]:
    """Details as they are read now, whenever they were stored: a guide stored as
    "Not scheme-specific" has no scheme, and one stored without a scheme year is
    of the first."""
    return {"schemeYear": FIRST_SCHEME_YEAR, **_with_schemes_as_now(details)}


def _with_schemes_as_now(details: dict[str, Any]) -> dict[str, Any]:
    """`details` with "Not scheme-specific" left out of its schemes."""
    schemes = details.get("schemes")
    if isinstance(schemes, list) and NOT_SCHEME_SPECIFIC in schemes:
        kept = [scheme for scheme in schemes if scheme != NOT_SCHEME_SPECIFIC]
        details = {**details, "schemes": kept}
    return details


# Where a document's record keeps what the guide is now, so that a list can filter
# and sort guides through indexes rather than work it out from their versions: its
# latest version's details, when it last changed, and which version that was.
CURRENT = "current"
UPDATED_AT = "updatedAt"
CURRENT_VERSION_ID = "versionId"


def current(document: Document, latest: Version | None) -> dict[str, Any]:
    """What `document` is now, as its record keeps it under `CURRENT`, given its
    latest version, if it has one.

    Its details are the latest version's, or the document's own where that version
    kept none (one saved before versions kept their own), with their schemes read as
    now. It last changed when that version was made, or, with none, when it was
    recorded.
    """
    details = (
        document.metadata
        if latest is None or latest.metadata is None
        else latest.metadata
    )
    return {
        **(
            {} if details is None else {"metadata": _with_schemes_as_now(dict(details))}
        ),
        UPDATED_AT: document.created_at if latest is None else latest.created_at,
        CURRENT_VERSION_ID: None if latest is None else latest.id,
    }


def search_details(document: Document, version: Version) -> dict[str, Any]:
    """The details search is given with a version, as they are answered: the
    version's own, or its document's for a version saved before versions kept their
    own. A save and a rebuild both give search these, so a rebuilt guide is the
    guide as it was saved."""
    details = document.metadata if version.metadata is None else version.metadata
    return details_as_now(dict(details or {}))


@dataclasses.dataclass(frozen=True)
class Document:
    """What a document is to the people using it, and the upload it came from.

    `metadata` is what the journey collected, uninterpreted: as a read answers it, its
    latest version's (see `records`). Its record keeps none, but for a document saved
    before versions kept their own.
    """

    id: ids.DocumentId
    upload_id: ids.UploadId
    file_id: ids.FileId
    created_at: dt.datetime
    filename: str | None = None
    metadata: dict[str, Any] | None = None

    def to_document(self) -> dict[str, Any]:
        return {
            "_id": self.id,
            **({} if self.metadata is None else {"metadata": self.metadata}),
            "source": {
                "uploadId": self.upload_id,
                "fileId": self.file_id,
                "filename": self.filename,
            },
            "createdAt": self.created_at,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Document:
        source = document["source"]
        return cls(
            id=document["_id"],
            upload_id=source["uploadId"],
            file_id=source["fileId"],
            filename=source.get("filename"),
            metadata=document.get("metadata"),
            created_at=document["createdAt"],
        )


@dataclasses.dataclass(frozen=True)
class GivenSection:
    """A section of a version as the version keeps it: the id it was given, and its
    heading as the version has it."""

    id: ids.SectionId
    heading: str | None = None


@dataclasses.dataclass(frozen=True)
class Version:
    """One conversion of a document: where its Markdown went, and who made it.

    `version_number` is the number the author gave it, as SharePoint numbers the Word
    document (`major.minor`), and None for a version stored before versions had one.
    The creator is who was signed in, not who owns the document - see `records`.
    """

    id: ids.VersionId
    document_id: ids.DocumentId
    content_url: str
    created_at: dt.datetime
    title: str | None = None
    version_number: str | None = None
    created_by_id: str | None = None
    created_by_display_name: str | None = None
    # Each section by its anchor, in its order, with its id and heading; None until
    # they are given - see `section_ids`.
    sections: Mapping[str, GivenSection] | None = None
    # The version this one's sections were matched with: None for a guide's first.
    follows: ids.VersionId | None = None
    # The upload it was converted from: None for a version stored before versions
    # kept it.
    upload_id: ids.UploadId | None = None
    file_id: ids.FileId | None = None
    # The guide's details as given with this version: None for one saved before
    # versions kept their own.
    metadata: Mapping[str, Any] | None = None
    # Where the maintainer said the document came from, as given and canonical: None
    # when they gave none, as for every version saved before there were source links.
    source_link: source_links.SourceLink | None = None

    def to_document(self) -> dict[str, Any]:
        created_by = (
            None
            if self.created_by_id is None
            else {"id": self.created_by_id, "displayName": self.created_by_display_name}
        )
        source = (
            None
            if self.upload_id is None
            else {"uploadId": self.upload_id, "fileId": self.file_id}
        )
        given = (
            {}
            if self.sections is None
            else {
                SECTION_IDS: [
                    {"anchor": anchor, "id": section.id, "heading": section.heading}
                    for anchor, section in self.sections.items()
                ]
            }
        )
        return {
            "_id": self.id,
            DOCUMENT_ID: self.document_id,
            "contentUrl": self.content_url,
            "title": self.title,
            "versionNumber": self.version_number,
            "createdBy": created_by,
            "createdAt": self.created_at,
            "source": source,
            **given,
            **({} if self.follows is None else {FOLLOWS: self.follows}),
            **({} if self.metadata is None else {"metadata": dict(self.metadata)}),
            **(
                {}
                if self.source_link is None
                else {
                    "sourceLink": {
                        "link": self.source_link.link,
                        "canonicalLink": self.source_link.canonical_link,
                    }
                }
            ),
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Version:
        created_by = document.get("createdBy") or {}
        source = document.get("source") or {}
        return cls(
            id=document["_id"],
            document_id=document[DOCUMENT_ID],
            content_url=document["contentUrl"],
            title=document.get("title"),
            version_number=document.get("versionNumber"),
            created_by_id=created_by.get("id"),
            created_by_display_name=created_by.get("displayName"),
            created_at=document["createdAt"],
            sections=(
                None
                if SECTION_IDS not in document
                else {
                    section["anchor"]: GivenSection(
                        ids.SectionId(section["id"]), section.get("heading")
                    )
                    for section in document[SECTION_IDS]
                }
            ),
            follows=document.get(FOLLOWS),
            upload_id=source.get("uploadId"),
            file_id=source.get("fileId"),
            metadata=document.get("metadata"),
            source_link=(
                None
                if "sourceLink" not in document
                else source_links.SourceLink(
                    document["sourceLink"]["link"],
                    document["sourceLink"]["canonicalLink"],
                )
            ),
        )


@dataclasses.dataclass(frozen=True)
class StoredDocument:
    """Where a converted guide went, and what it turned out to be."""

    document_id: ids.DocumentId
    version_id: ids.VersionId
    content: str
    title: str
    sections: int
    images: int
    # How long converting took in each stage, in milliseconds, by the stage's name
    # (see `service.convert`): for the metrics, never for the record.
    stage_millis: Mapping[str, float] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class DocumentSummary:
    """A document and its newest version, if it has one."""

    document: Document
    latest_version: Version | None = None


@dataclasses.dataclass(frozen=True)
class OptionCount:
    """One value of a filter, and how many documents have it; with no label, how
    many have none of the filter's values. A retired value is one the reference
    data no longer has, which can be counted but not chosen."""

    label: str | None
    short_label: str | None
    count: int
    retired: bool = False


@dataclasses.dataclass(frozen=True)
class DocumentPage:
    """One page of documents; `next_cursor` is None on the last. `counts` has, for
    each filter, its values with how many documents have each: None on every page
    but the first."""

    items: list[DocumentSummary]
    next_cursor: ids.DocumentId | None = None
    counts: dict[str, list[OptionCount]] | None = None
