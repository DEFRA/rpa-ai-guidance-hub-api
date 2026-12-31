"""Turning an uploaded .docx into a stored version of a document, starting its save,
and listing documents.

Converting is one operation, in the order the pieces become known: read the document
cdp-uploader delivered, parse it, and store the version it makes. What comes back is
where that version went, which is what the record in the database points at.

Two buckets, and they are different kinds of thing. The source bucket is somebody
else's layout - cdp-uploader owns those keys - and is only ever read. The docs bucket
is this service's, and holds a document laid out so that its versions share one set
of pictures:

    s3://<docs>/<document id>/assets/<digest>.<ext>
    s3://<docs>/<document id>/<version id>/content.md

The pictures sit above the versions because they belong to the document rather than
to any one version of it: a picture is named by the digest of its own bytes, so two
versions drawing the same picture name the same file, and converting a document again
rewrites the Markdown without duplicating a single image. What makes that work is the
`../assets` the stored file carries - a *relative* address, resolving to the same
place from every version - and `store.resolved` is what turns it back into an S3 key
for anything that has to fetch one.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from app import config
from app.common import tracing
from app.guidance import errors, ids, models, records, schemas
from app.guidance.documents import store
from app.guidance.documents.staging import models as staging_models
from app.guidance.parsing import parser
from app.reference import service as reference_service

if TYPE_CHECKING:
    import pymongo.asynchronous.database

    from app.guidance import conversion
    from app.guidance.documents.staging import store as staging_store

logger = logging.getLogger(__name__)

# What an uploaded document's object is named, by cdp-uploader or by a batch's import:
# the upload it belonged to and the file within it, both uuids. Matched before anything
# is read, because a key is supplied by a caller and a store reads whatever key it is
# given.
_UPLOAD_KEY = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


# The stages of converting that `convert` times, as they are named in the metrics.
STAGE_READ = "read"
STAGE_PARSE = "parse"
STAGE_STORE = "store"


def _millis_since(started: float) -> float:
    return (time.perf_counter() - started) * 1000


# What a stored version calls its pictures. Relative, and one step up, so that every
# version of a document resolves it to the same place: the pictures are the
# document's, not the version's.
_ASSETS = "../assets"


class SourceRefusedError(ValueError):
    """Raised for a source location this service will not read."""


class SourceMissingError(LookupError):
    """Raised when the source document is not where the caller said it was."""


def read_asset(
    document_id: ids.DocumentId, name: str, s3_client: Any = None
) -> bytes | None:
    """The bytes of one of a document's pictures, or None if it is not there.

    Pictures belong to the document, not to any version of it: see the module
    docstring.
    """
    base = f"s3://{config.get_config().managed_docs_s3_bucket}"
    document = store.document_url(base, str(document_id))
    return store.load_asset(document, "./assets", name, s3_client=s3_client)


class UnknownFilterValueError(ValueError):
    """Raised when a list is narrowed to a value the reference data does not have."""


class GuidanceService:
    def __init__(self, s3_client: Any = None) -> None:
        self._s3 = s3_client

    def convert(
        self,
        source_url: str,
        document_id: ids.DocumentId | None = None,
        version_id: ids.VersionId | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> models.StoredDocument:
        return convert(
            source_url,
            document_id=document_id,
            version_id=version_id,
            s3_client=self._s3,
            on_progress=on_progress,
        )


def convert(
    source_url: str,
    document_id: ids.DocumentId | None = None,
    version_id: ids.VersionId | None = None,
    s3_client: Any = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> models.StoredDocument:
    """Convert the .docx at `source_url` into a stored version of a document.

    Takes the URL cdp-uploader's status reports rather than a bucket and a key,
    because that is the form it arrives in and taking it apart only to put it back
    together is two chances to do it differently.

    `on_progress` is told how far storing the version has got - see `store.save`.

    Raises:
        SourceRefusedError: if the caller named a location this will not read.
        SourceMissingError: if there is nothing there.
        DocumentParseError: if what is there is not a Word document.
    """
    settings = config.get_config()
    _refuse_anything_but_an_upload(source_url, settings.source_docs_s3_bucket)

    started = time.perf_counter()
    source = store.read(source_url, s3_client=s3_client)
    if source is None:
        message = f"No document at {source_url}"
        raise SourceMissingError(message)
    read = _millis_since(started)

    started = time.perf_counter()
    document = parser.parse_docx(source)
    parse = _millis_since(started)

    document_id = document_id or ids.new_document_id()
    version_id = version_id or ids.new_version_id()

    into = store.version_url(
        f"s3://{settings.managed_docs_s3_bucket}", document_id, version_id
    )

    started = time.perf_counter()
    content = store.save(
        document, into, _ASSETS, s3_client=s3_client, on_progress=on_progress
    )
    stored = _millis_since(started)

    return models.StoredDocument(
        document_id=document_id,
        version_id=version_id,
        content=content,
        title=document.title,
        sections=len(document.sections),
        images=len(document.images),
        stage_millis={STAGE_READ: read, STAGE_PARSE: parse, STAGE_STORE: stored},
    )


def _refuse_anything_but_an_upload(source_url: str, expected: str) -> None:
    """Refuse a source location that is not an uploaded document's.

    The URL comes from a caller and the store reads whatever it is given, so without
    this the endpoint reads any object the service's credentials can reach. All three
    parts are checked: the scheme because a `file://` URL would read this container's
    own disk, the bucket because it says *whose* objects these are, and the shape of
    the key because a bucket alone would still allow anything that ever landed in it.
    """
    parsed = urllib.parse.urlsplit(source_url)

    if parsed.scheme != "s3":
        message = f"{source_url!r} is not an s3:// location"
        raise SourceRefusedError(message)

    if parsed.netloc != expected:
        message = (
            f"{parsed.netloc!r} is not the bucket uploaded documents are delivered to"
        )
        raise SourceRefusedError(message)

    if not _UPLOAD_KEY.match(parsed.path.lstrip("/")):
        message = f"{parsed.path!r} is not the shape of an uploaded document's key"
        raise SourceRefusedError(message)


# The filters that list, for each of their values, how many guides have it.
COUNTED_FILTERS = ("scheme", "system", "audience")

# The details whose counts include the guides with none of their values: a guide
# specific to no scheme has none, and is a choice of its own.
_COUNTING_NONE = ("schemes",)


_FILTER_KEYS: dict[str, reference_service.ReferenceType] = {
    "scheme": "schemes",
    "system": "systems",
    "audience": "audience",
    "guidance_type": "guidanceType",
}


def _filters() -> dict[str, tuple[str, list[dict[str, str]]]]:
    """Each filter's name, the metadata key it narrows, and its reference data."""
    return {
        name: (key, reference_service.options(key))
        for name, key in _FILTER_KEYS.items()
    }


def chosen_filters(
    given: Mapping[str, Sequence[str] | None], *, no_scheme: bool
) -> dict[str, list[str | None]]:
    """The filters given, by name, with None among the schemes for the guides
    specific to no scheme."""
    chosen: dict[str, list[str | None]] = {
        name: list(values) for name, values in given.items() if values
    }
    if no_scheme:
        chosen["scheme"] = [*chosen.get("scheme", []), None]
    return chosen


def metadata_filters(
    requested: Mapping[str, Sequence[str | None]],
) -> dict[str, list[str | None]]:
    """Map filter names to the metadata keys they narrow, checking each value.
    None is the guides with none of the filter's values.

    Raises:
        UnknownFilterValueError: if a value is not in the reference data.
    """
    metadata: dict[str, list[str | None]] = {}
    for name, values in requested.items():
        key = _FILTER_KEYS[name]
        given = {value for value in values if value is not None}
        unknown = sorted(reference_service.unknown_values(key, given))
        if unknown:
            message = (
                f"Unknown {name} {', '.join(unknown)}; "
                f"expected one of {', '.join(sorted(reference_service.labels(key)))}"
            )
            raise UnknownFilterValueError(message)
        metadata[key] = list(values)
    return metadata


async def option_counts(
    database: pymongo.asynchronous.database.AsyncDatabase,
    metadata: Mapping[str, Sequence[str | None]],
    only: Sequence[ids.DocumentId] | None = None,
) -> dict[str, list[models.OptionCount]]:
    """For each counted filter, the values the documents have, each with how many
    have it given the other filters chosen, and any value chosen even if none has
    it; in the reference data's order, labelled as it labels them. Guides with no
    scheme are counted after the schemes, with no label. Only the documents of
    `only`, if given.
    """
    known = _filters()
    keys = {name: known[name][0] for name in COUNTED_FILTERS}
    counted = await records.count_values(
        database,
        metadata=metadata,
        keys=list(keys.values()),
        counting_none=_COUNTING_NONE,
        only=only,
    )
    return {
        name: _counted_options(counted[key], metadata.get(key, []), known[name][1])
        for name, key in keys.items()
    }


def _counted_options(
    counted: Mapping[str | None, int],
    chosen: Sequence[str | None],
    options: Sequence[Mapping[str, str]],
) -> list[models.OptionCount]:
    """The values to show for one filter: those counted, and those chosen at 0.
    A value the reference data no longer has comes after those it has, marked
    retired, and the guides with none of them (None) after that."""
    counts = {**dict.fromkeys(chosen, 0), **counted}
    short_labels: dict[str | None, str | None] = {
        option["label"]: option.get("shortLabel") for option in options
    }
    order = {label: position for position, label in enumerate(short_labels)}
    labels = sorted(
        counts,
        key=lambda label: (label is None, order.get(label, len(order)), label or ""),
    )
    return [
        models.OptionCount(
            label=label,
            short_label=short_labels.get(label),
            count=counts[label],
            retired=label is not None and label not in short_labels,
        )
        for label in labels
    ]


# How a list can be sorted, by when each guide last changed: newest first or not.
SORTS = {"updated-newest": True, "updated-oldest": False}


async def list_page(  # noqa: PLR0913 - each is a separate part of the query
    database: pymongo.asynchronous.database.AsyncDatabase,
    *,
    filters: Mapping[str, Sequence[str | None]],
    after: ids.DocumentId | None,
    limit: int,
    sort: str = "updated-newest",
) -> models.DocumentPage:
    """A page of documents, in order of when each last changed, each with its
    newest version, and every filter's values with their counts.

    A document matches a filter if it has any of the values given, and must match
    every filter given. `after` is the last document of the previous page.

    Raises:
        UnknownFilterValueError: if a filter value is not in the reference data.
        records.UnknownCursorError: if `after` is not a document.
    """
    metadata = metadata_filters(filters)

    # One more than a page, to know whether there is another.
    found = await records.list_documents(
        database,
        metadata=metadata,
        after=after,
        limit=limit + 1,
        newest_first=SORTS[sort],
    )
    documents = found[:limit]
    latest = await records.latest_versions_of(
        database, [document.id for document in documents]
    )

    return models.DocumentPage(
        items=[
            models.DocumentSummary(document, latest.get(document.id))
            for document in documents
        ],
        next_cursor=documents[-1].id if len(found) > limit else None,
        counts=await option_counts(database, metadata),
    )


@dataclasses.dataclass(frozen=True)
class Saving:
    """A save under way, or finished, by the file's staging record."""

    staged: staging_models.StagedDocument


@dataclasses.dataclass(frozen=True)
class Saved:
    """The upload was saved already, as this guide."""

    document_id: ids.DocumentId


class SavingService:
    """Starts the save of a staged upload, as a guide of its own or as a new version of
    one there is already. The save itself runs off the queue (see `conversion`).

    Starting the same upload's save again never starts a second one. A finished guide is
    answered as it is, a save under way is followed, and a save that failed, or has had no
    update for a while, is started again under the ids its first attempt reserved. A save
    is finished once it is marked complete, not once its document is committed: search is
    given the version between the two, so a save that failed there is started again too,
    for the file the document was made from, whichever file of the upload is named.
    """

    def __init__(
        self,
        database: pymongo.asynchronous.database.AsyncDatabase,
        staging: staging_store.StagingStore,
        submitter: conversion.ConversionSubmitter,
    ) -> None:
        self._database = database
        self._staging = staging
        self._submitter = submitter

    async def save_guide(
        self,
        new: schemas.NewDocument,
        *,
        batch_id: ids.FileId | None = None,
        claimed_link: str | None = None,
    ) -> Saving | Saved:
        """Start saving an upload as a guide of its own. A file of a batch is saved only
        from that batch, `batch_id`. With `claimed_link`, a canonical source link, it is
        refused if another upload's save has claimed the same one.

        A file whose ids are reserved for a new version of a guide there is already is
        refused: saving it as a new guide would make a live version of that one.

        Raises:
            errors.SaveRefusedError: if the save is not started.
        """
        already = await records.find_by_upload(self._database, new.source.upload_id)

        if already is not None:
            return await self._save_guide_again(already, new, batch_id, claimed_link)

        staged, document_id, version_id = await self._reserved(
            new.source, batch_id=batch_id
        )

        if await self._of_another_upload(document_id, new.source.upload_id):
            message = (
                f"File {new.source.file_id} is being made into a version of "
                f"{document_id}"
            )

            raise errors.ReservedElsewhereError(message)

        return await self._start(
            staged, _job(new, staged, document_id, version_id), claimed_link
        )

    async def save_version(
        self,
        document_id: ids.DocumentId,
        new: schemas.NewVersion,
        *,
        batch_id: ids.FileId | None = None,
    ) -> Saving | Saved:
        """Start saving an upload as a new version of `document_id`, in place of the
        version `new` says it replaces. A file of a batch is saved only from that batch,
        `batch_id`.

        The upload's ids are reserved under the guide's own id, so the file's staging
        record names the guide it is saved into.

        Raises:
            errors.SaveRefusedError: if the save is not started.
        """
        if await records.find(self._database, document_id) is None:
            message = f"No guide {document_id}"
            raise errors.NoSuchGuideError(message)

        saved_from = await records.file_saved_as_version(
            self._database, document_id, new.source.upload_id
        )

        if saved_from is None:
            await self._require_latest(
                document_id, new.replaces_version_id, new.source.upload_id
            )

            return await self._start_version(document_id, new, batch_id)

        if await self._finished(saved_from):
            return Saved(document_id)

        return await self._start_version(
            document_id, _from_file(new, saved_from), batch_id
        )

    async def _save_guide_again(
        self,
        already: models.Document,
        new: schemas.NewDocument,
        batch_id: ids.FileId | None,
        claimed_link: str | None,
    ) -> Saving | Saved:
        """Finish the save of an upload whose document is there already."""
        if await self._finished(already.file_id):
            return Saved(already.id)

        new = _from_file(new, already.file_id)
        staged, document_id, version_id = await self._reserved(
            new.source, batch_id=batch_id
        )

        return await self._start(
            staged, _job(new, staged, document_id, version_id), claimed_link
        )

    async def _start_version(
        self,
        document_id: ids.DocumentId,
        new: schemas.NewVersion,
        batch_id: ids.FileId | None,
    ) -> Saving:
        staged, reserved_for, version_id = await self._reserved(
            new.source, document_id, batch_id=batch_id
        )

        if reserved_for != document_id:
            message = f"File {new.source.file_id} is being made into {reserved_for}"
            raise errors.ReservedElsewhereError(message)

        job = _job(new, staged, document_id, version_id, new.replaces_version_id)

        return await self._start(staged, job)

    async def _require_latest(
        self,
        document_id: ids.DocumentId,
        replaced: ids.VersionId,
        upload_id: ids.UploadId,
    ) -> None:
        """Refuse unless the guide's latest version is `replaced`, or is made from
        `upload_id`: this upload's own, committed since it was looked for."""
        latest = await records.latest_version(self._database, document_id)

        if latest is not None and (
            latest.id == replaced or latest.upload_id == upload_id
        ):
            return

        message = f"Version {replaced} is not the latest version of guide {document_id}"

        raise errors.ReplacedVersionError(message, latest.id if latest else None)

    async def _finished(self, file_id: ids.FileId) -> bool:
        """Whether the upload's save was marked complete, or its staging record has
        expired, so that no save can be followed or started again."""
        staged = await self._staging.get(file_id)

        return staged is None or staged.promoted_at is not None

    async def _reserved(
        self,
        source: schemas.Source,
        document_id: ids.DocumentId | None = None,
        *,
        batch_id: ids.FileId | None,
    ) -> tuple[staging_models.StagedDocument, ids.DocumentId, ids.VersionId]:
        """The upload's staging record, and the document and version ids reserved on it:
        `document_id`, for a new version of it, unless others were reserved before."""
        not_staged = f"No staged file {source.file_id}: never delivered, or expired"

        staged = await self._staging.get(source.file_id)

        if staged is None:
            raise errors.NotStagedError(not_staged)

        # An uploaded file is keyed by the upload it belongs to, so a file id paired
        # with another upload's id is a mistake, and would record this file against the
        # wrong upload.
        if staged.upload_id != source.upload_id:
            message = f"File {source.file_id} is not part of upload {source.upload_id}"
            raise errors.NotInUploadError(message)

        if staged.batch_id != batch_id:
            message = (
                f"File {source.file_id} is part of batch {staged.batch_id}"
                if staged.batch_id
                else f"File {source.file_id} is not part of batch {batch_id}"
            )
            raise errors.NotInBatchError(message)

        if not staged.processing.is_parsed:
            message = f"File {source.file_id} is {staged.processing.status}, not parsed"
            raise errors.NotParsedError(message)

        reserved = await self._staging.reserve_ids(source.file_id, document_id)

        if (
            reserved is None
            or reserved.document_id is None
            or reserved.version_id is None
        ):
            # Expired between reading it and reserving on it.
            raise errors.NotStagedError(not_staged)

        return reserved, reserved.document_id, reserved.version_id

    async def _of_another_upload(
        self, document_id: ids.DocumentId, upload_id: ids.UploadId
    ) -> bool:
        """Whether `document_id` is a guide there already, made from another upload,
        so the file's ids are reserved for a new version of it. A guide made from
        `upload_id` is this upload's own, committed since it was looked for."""
        found = await records.find(self._database, document_id)

        return found is not None and found.upload_id != upload_id

    async def _start(
        self,
        staged: staging_models.StagedDocument,
        job: schemas.ConversionJob,
        claimed_link: str | None = None,
    ) -> Saving:
        """Send the job, unless its save is under way or done."""
        if await self._staging.start_saving(staged.file_id, claimed_link=claimed_link):
            await self._send(job)

        return Saving(await self._staging.get(staged.file_id) or staged)

    async def _send(self, job: schemas.ConversionJob) -> None:
        try:
            await self._submitter.submit(job)
        except Exception as unsent:
            logger.exception("Could not send the conversion of file %s", job.file_id)

            # It is there already when an earlier attempt failed after committing it.
            document = await records.find(self._database, job.document_id)

            await self._staging.fail_saving(
                job.file_id,
                "The conversion could not be started",
                staging_models.ProcessingErrorCode.NOT_STARTED,
                committed=document is not None,
            )

            message = "The conversion could not be started; try again"

            raise errors.NotStartedError(message) from unsent


def _from_file[New: schemas.NewDocument](new: New, file_id: ids.FileId) -> New:
    """`new`, for the file its save was started from: a save is finished under the ids
    that file reserved, whichever file of the upload is named."""
    source = new.source.model_copy(update={"file_id": file_id})

    return new.model_copy(update={"source": source})


def _job(
    new: schemas.NewDocument,
    staged: staging_models.StagedDocument,
    document_id: ids.DocumentId,
    version_id: ids.VersionId,
    follows: ids.VersionId | None = None,
) -> schemas.ConversionJob:
    """The job that saves the staged upload as that version of that document, which
    replaces `follows`."""
    return schemas.ConversionJob(
        file_id=staged.file_id,
        source_url=f"s3://{config.get_config().source_docs_s3_bucket}/{staged.path}",
        document_id=document_id,
        version_id=version_id,
        request=new,
        follows=follows,
        trace_id=tracing.ctx_trace_id.get(None),
    )
