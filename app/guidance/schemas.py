"""The shapes a document takes over HTTP: what a caller sends, and what it is answered.

Pydantic, because these are validated on the way in, written into the OpenAPI document,
and spelt in camelCase on the wire. The service itself works with `models`; these
convert to and from them, and know nothing of how anything is stored. The job that a
save puts on the queue is here too, as it carries the request.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any

import pydantic

from app.guidance import ids, link_targets, links, models, source_links

# The digits a version number is written in: ASCII only, where `str.isdigit` would
# also take superscripts and other scripts' digits.
_DIGITS = frozenset("0123456789")


def _is_whole_number(text: str) -> bool:
    return text != "" and set(text) <= _DIGITS


def _major_minor(number: str) -> str:
    """Refuse anything but two whole numbers with a full stop between them, as
    SharePoint numbers a version of a Word document: `1.0`, `12.3`."""
    major, stop, minor = number.partition(".")
    if not (stop and _is_whole_number(major) and _is_whole_number(minor)):
        message = (
            "must be two whole numbers with a full stop between them, for example 1.0"
        )
        raise ValueError(message)
    return number


VersionNumber = Annotated[str, pydantic.AfterValidator(_major_minor)]


def _not_blank(title: str) -> str:
    """Refuse a blank title here: search refuses it only after the version is saved."""
    if not title.strip():
        message = "must not be blank"
        raise ValueError(message)
    return title


Title = Annotated[str, pydantic.AfterValidator(_not_blank)]


def _names_a_document(link: str) -> str:
    """Refuse a link that names no Word document for certain. The details screen checks
    it first (`CheckedSourceLink`), so this is for any other caller."""
    source_links.checked(link)
    return link


SourceLinkGiven = Annotated[str, pydantic.AfterValidator(_names_a_document)]


class Source(pydantic.BaseModel):
    """Which upload the document is, as the front end knows it.

    Only names it: where the file is, and whether it parsed, are read from its
    staging record, so the caller never says where to read from.
    """

    upload_id: ids.UploadId = pydantic.Field(alias="uploadId")
    file_id: ids.FileId = pydantic.Field(
        alias="fileId",
        description=(
            "The file's id: cdp-uploader's, or the batch's for a guide from a batch"
        ),
    )
    filename: str | None = None


class Person(pydantic.BaseModel):
    """Someone the auth provider knows.

    The id is the machine identifier and is what anything should match on; the
    display name is carried beside it so that a listing can say who made a version
    without asking a directory. That name is a copy taken at the time and will go
    stale if the person is renamed, which is the price of not needing the directory.
    """

    id: str
    display_name: str | None = pydantic.Field(default=None, alias="displayName")


class NewDocument(pydantic.BaseModel):
    """An upload to convert, what its author said about the document, and the
    title and number they gave this version of it."""

    source: Source
    metadata: dict[str, Any]
    title: Title | None = pydantic.Field(
        default=None,
        description="The title the maintainer confirmed, not blank; the one read from "
        "the file when not given",
    )
    version_number: VersionNumber = pydantic.Field(
        alias="versionNumber",
        description="Two whole numbers with a full stop between them, such as 1.0",
    )
    created_by: Person | None = pydantic.Field(default=None, alias="createdBy")
    source_link: SourceLinkGiven | None = pydantic.Field(
        default=None,
        alias="sourceLink",
        description="Where the maintainer says the document came from: a SharePoint "
        "link to a named Word document, or a Document ID link",
    )

    def document_for(
        self, document_id: ids.DocumentId, created_at: dt.datetime
    ) -> models.Document:
        """The document this request makes, once it has an id."""
        return models.Document(
            id=document_id,
            upload_id=self.source.upload_id,
            file_id=self.source.file_id,
            filename=self.source.filename,
            created_at=created_at,
        )

    def version_for(
        self, stored: models.StoredDocument, created_at: dt.datetime
    ) -> models.Version:
        """The version this request makes, once its content is stored."""
        return models.Version(
            id=stored.version_id,
            document_id=stored.document_id,
            content_url=stored.content,
            title=self.title or stored.title,
            version_number=self.version_number,
            metadata=self.metadata,
            created_by_id=self.created_by.id if self.created_by else None,
            created_by_display_name=(
                self.created_by.display_name if self.created_by else None
            ),
            created_at=created_at,
            upload_id=self.source.upload_id,
            file_id=self.source.file_id,
            source_link=(
                None
                if self.source_link is None
                else source_links.checked(self.source_link)
            ),
        )


class NewVersion(NewDocument):
    """An upload to convert into a new version of a guide, and the version it
    replaces."""

    replaces_version_id: ids.VersionId = pydantic.Field(
        alias="replacesVersionId",
        description="The guide's latest version when the maintainer chose to "
        "replace it",
    )


class ConversionJob(pydantic.BaseModel):
    """One upload to convert and save: everything the work needs, so nothing has to be
    asked of the request that started it, which has been answered by the time it runs."""

    file_id: ids.FileId
    source_url: str
    document_id: ids.DocumentId
    version_id: ids.VersionId
    request: NewDocument
    # The version this one replaces: None for a guide's first.
    follows: ids.VersionId | None = None
    # The request's trace id, so that the work, and what it asks of search, is traced
    # with it. None for a request that had none.
    trace_id: str | None = None


class Version(pydantic.BaseModel):
    """One conversion: where its Markdown went, and who made it.

    The content URL is the whole of where. The pictures are named by the file itself,
    in addresses relative to that URL, so anything holding it can reach them and a
    second field pointing at them would be free to disagree with the file.

    The title is the one the maintainer confirmed for this version, which starts as
    the stored document's own, so that a list of versions reads as something a person
    can follow. The version number is the author's, and null for a version stored
    before versions had one.
    """

    id: ids.VersionId
    content_url: str = pydantic.Field(alias="contentUrl")
    title: str | None = None
    version_number: str | None = pydantic.Field(default=None, alias="versionNumber")
    created_by: Person | None = pydantic.Field(default=None, alias="createdBy")
    created_at: dt.datetime = pydantic.Field(alias="createdAt")
    source_link: str | None = pydantic.Field(default=None, alias="sourceLink")

    @classmethod
    def from_model(cls, version: models.Version) -> Version:
        created_by = (
            None
            if version.created_by_id is None
            else Person(
                id=version.created_by_id,
                displayName=version.created_by_display_name,
            )
        )
        return cls(
            id=version.id,
            contentUrl=version.content_url,
            title=version.title,
            versionNumber=version.version_number,
            createdBy=created_by,
            createdAt=version.created_at,
            sourceLink=version.source_link.link if version.source_link else None,
        )


def _details_of(
    document: models.Document, latest: models.Version | None
) -> dict[str, Any]:
    """The details given with `latest`, the version answered with them, as a later
    version may be saved between reading the document and reading its versions. The
    document's own where that version kept none: one saved before versions did."""
    if latest is None or latest.metadata is None:
        return models.details_as_now(document.metadata or {})
    return models.details_as_now(dict(latest.metadata))


class Document(pydantic.BaseModel):
    """A document as it is answered: what it is, where it came from, when it was
    recorded, and every version of it there has been.

    `createdAt` is when the document was recorded, which is when its first version
    was: the moment it went live, since every upload does.
    """

    id: ids.DocumentId
    metadata: dict[str, Any]
    source: Source
    created_at: dt.datetime = pydantic.Field(alias="createdAt")
    versions: list[Version]

    @classmethod
    def from_model(
        cls, document: models.Document, versions: list[models.Version]
    ) -> Document:
        return cls(
            id=document.id,
            metadata=_details_of(document, versions[0] if versions else None),
            source=Source(
                uploadId=document.upload_id,
                fileId=document.file_id,
                filename=document.filename,
            ),
            createdAt=document.created_at,
            versions=[Version.from_model(version) for version in versions],
        )


class DocumentSummary(pydantic.BaseModel):
    """A document as listed, with its newest version, and when the document was
    recorded (as for `Document`)."""

    id: ids.DocumentId
    metadata: dict[str, Any]
    source: Source
    created_at: dt.datetime = pydantic.Field(alias="createdAt")
    latest_version: Version | None = pydantic.Field(alias="latestVersion")

    model_config = pydantic.ConfigDict(populate_by_name=True)

    @classmethod
    def from_model(cls, summary: models.DocumentSummary) -> DocumentSummary:
        document = summary.document
        latest = summary.latest_version
        return cls(
            id=document.id,
            metadata=_details_of(document, latest),
            source=Source(
                uploadId=document.upload_id,
                fileId=document.file_id,
                filename=document.filename,
            ),
            createdAt=document.created_at,
            latestVersion=None if latest is None else Version.from_model(latest),
        )


class OptionCount(pydantic.BaseModel):
    """One value of a filter, labelled as the reference data labels it, and how many
    of the guides have it given the other filters chosen."""

    label: str | None = pydantic.Field(
        description="Null for the guides with none of the filter's values"
    )
    short_label: str | None = pydantic.Field(alias="shortLabel")
    count: int
    retired: bool = pydantic.Field(
        description="Not in the reference data any more: counted, but not a choice"
    )

    model_config = pydantic.ConfigDict(populate_by_name=True)

    @classmethod
    def from_model(cls, option: models.OptionCount) -> OptionCount:
        return cls(
            label=option.label,
            shortLabel=option.short_label,
            count=option.count,
            retired=option.retired,
        )


def counts_from_model(
    counts: dict[str, list[models.OptionCount]],
) -> dict[str, list[OptionCount]]:
    """Each filter's values with their counts, by the filter's name."""
    return {
        name: [OptionCount.from_model(option) for option in options]
        for name, options in counts.items()
    }


class DocumentPage(pydantic.BaseModel):
    """One page of documents; `nextCursor` is null on the last. `counts` has, for
    each filter by its name (`scheme`, `system`, `audience`), the values the guides
    have, each with how many, so a page can offer the filters from this one call. It
    is given with the first page only, and is null on the pages after: it is the same
    on every page."""

    items: list[DocumentSummary]
    next_cursor: ids.DocumentId | None = pydantic.Field(alias="nextCursor")
    counts: dict[str, list[OptionCount]] | None

    model_config = pydantic.ConfigDict(populate_by_name=True)

    @classmethod
    def from_model(cls, page: models.DocumentPage) -> DocumentPage:
        return cls(
            items=[DocumentSummary.from_model(item) for item in page.items],
            nextCursor=page.next_cursor,
            counts=None if page.counts is None else counts_from_model(page.counts),
        )


class ListedLink(pydantic.BaseModel):
    """A link to a document or a folder, by its id, the address the guide's content
    gives it, its kind, its words and the picture it holds, if any: a reader pairs it
    with a link it shows by the address and the words, or the picture for a link with
    no words, whatever their order."""

    id: str
    href: str
    kind: link_targets.Kind
    text: str
    picture: str | None


class GuideLinks(pydantic.BaseModel):
    """A guide's links to documents and folders, in order, and the version they are
    of: a reader pairs them only with that version, as a save records a version's links
    after the version itself. None when there are none."""

    version_id: ids.VersionId | None = pydantic.Field(alias="versionId")
    items: list[ListedLink]

    @classmethod
    def from_models(cls, found: list[links.ListedLink]) -> GuideLinks:
        return cls(
            versionId=found[0].link.version_id if found else None,
            items=[
                ListedLink(
                    id=listed.link.id,
                    href=listed.href,
                    kind=listed.link.kind,
                    text=listed.link.text,
                    picture=listed.link.picture,
                )
                for listed in found
            ],
        )


class LinkedGuide(pydantic.BaseModel):
    """The guide in the hub that a link goes to, and why."""

    guide_id: ids.DocumentId = pydantic.Field(alias="guideId")
    title: str | None
    because: links.Because

    @classmethod
    def of(cls, linked: links.LinkedGuide | None) -> LinkedGuide | None:
        if linked is None:
            return None
        return cls(guideId=linked.id, title=linked.title, because=linked.because)


class NewChoice(pydantic.BaseModel):
    """The guide in the hub a maintainer chooses for a link."""

    guide_id: ids.DocumentId = pydantic.Field(alias="guideId")


class Reach(pydantic.BaseModel):
    """How many links, in how many guides, a choice for one of them changes."""

    links: int
    guides: int


class LinkNow(pydantic.BaseModel):
    """A link in a guide's latest version that names a document or a folder: its kind
    as its address shows it, its words, the link as written, the file or folder it
    names (none for a Document ID link that names none), the guide in the hub it goes
    to instead, if any, and how far a choice for it would reach."""

    id: str
    kind: link_targets.Kind
    text: str
    link: str
    file_name: str | None = pydantic.Field(alias="fileName")
    goes_to: LinkedGuide | None = pydantic.Field(alias="goesTo")
    matched: LinkedGuide | None
    reach: Reach

    @classmethod
    def from_model(cls, now: links.LinkNow) -> LinkNow:
        return cls(
            id=now.link.id,
            kind=now.link.kind,
            text=now.link.text,
            link=now.link.source_link,
            fileName=now.link.file_name,
            goesTo=LinkedGuide.of(now.goes_to),
            matched=LinkedGuide.of(now.matched),
            reach=Reach(links=now.reach.links, guides=now.reach.guides),
        )


class SourceLinkCheck(pydantic.BaseModel):
    """A SharePoint link a maintainer gives for the document they upload."""

    link: str


class CheckedSourceLink(pydantic.BaseModel):
    """A source link's canonical link when it is taken, or why it is not."""

    canonical_link: str | None = pydantic.Field(alias="canonicalLink")
    refusal: source_links.Refusal | None

    @classmethod
    def of(cls, link: str) -> CheckedSourceLink:
        try:
            checked = source_links.checked(link)
        except source_links.RefusedSourceLinkError as refused:
            return cls(canonicalLink=None, refusal=refused.reason)
        return cls(canonicalLink=checked.canonical_link, refusal=None)
