"""The endpoints that save an upload as a guide or as a new version of one, and that
read guides back.

A save answers at once and runs off the queue (see `conversion`); the caller follows it
on the file's staging record. The upload's details and the ids it is saved under come
from that record, not from the caller, so a repeated submission finishes the same save.
The routes say "guides", as the front end does; underneath, a guide is a document with
versions (see `records`).
"""

from __future__ import annotations

import mimetypes
from logging import getLogger
from typing import TYPE_CHECKING, Annotated, Any, Literal

import fastapi
from fastapi.concurrency import run_in_threadpool

from app import config
from app.common import mongo, s3, tracing
from app.guidance import (
    conversion,
    guide_links,
    ids,
    linked_guides,
    links,
    records,
    schemas,
    service,
)
from app.guidance.documents import store
from app.guidance.documents.staging import models as staging_models
from app.guidance.documents.staging import router as staging_router
from app.guidance.documents.staging import schemas as staging_schemas
from app.guidance.documents.staging import store as staging_store

if TYPE_CHECKING:
    import pymongo.asynchronous.database

router = fastapi.APIRouter(prefix="/guides", tags=["guides"])
logger = getLogger(__name__)

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

# A picture is named by a digest and an extension: no separators, so no way out of
# the assets directory.
ASSET_NAME = r"^[A-Za-z0-9]+\.[A-Za-z0-9]+$"

# Only these are served as assets, matching what the front end will pass on.
ALLOWED_ASSET_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})

Database = Annotated[
    "pymongo.asynchronous.database.AsyncDatabase", fastapi.Depends(mongo.get_db)
]
S3Client = Annotated[Any, fastapi.Depends(s3.get_s3_client)]
Staging = Annotated[
    staging_store.StagingStore, fastapi.Depends(staging_router.get_staging_store)
]


async def _answered(
    database: pymongo.asynchronous.database.AsyncDatabase, document_id: ids.DocumentId
) -> schemas.Document:
    """A document and its versions, read back as they now stand."""
    document = await records.find(database, document_id)
    if document is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No guide {document_id}",
        )

    versions = await records.versions_of(database, document_id)
    return schemas.Document.from_model(document, versions)


def get_conversion_submitter(
    request: fastapi.Request,
) -> conversion.ConversionSubmitter:
    """The queue the app started with."""
    submitter: conversion.ConversionSubmitter = request.app.state.conversion_submitter
    return submitter


Submitter = Annotated[
    conversion.ConversionSubmitter, fastapi.Depends(get_conversion_submitter)
]


@router.post(
    "",
    status_code=fastapi.status.HTTP_202_ACCEPTED,
    responses={
        fastapi.status.HTTP_200_OK: {
            "model": schemas.Document,
            "description": "The upload was converted already: its document",
        },
        fastapi.status.HTTP_409_CONFLICT: {
            "description": "The file has not parsed, or is being made into a version "
            "of a guide there is already",
        },
        fastapi.status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "The conversion could not be started; try again",
        },
    },
)
async def create_document(
    new: schemas.NewDocument,
    database: Database,
    response: fastapi.Response,
    staging: Staging,
    submitter: Submitter,
) -> staging_schemas.StagedDocumentResponse | schemas.Document:
    """Start converting an upload into a document, and answer where to follow it.

    The answer is the file's staging record, also named by `Location`: it says how
    far the save has got, and once it is complete, the document it made.

    Submitting the same upload again never starts a second save. The journey ahead of
    this can be submitted more than once - a refresh, a back button, a retried request
    - and every one of those means the same version of the same document: a finished
    document is answered as it is (200), a save under way is answered as it stands,
    and a save that failed, or has had no update for a while, is started again under
    the ids its first attempt reserved. A save is finished once it is marked
    complete, not once its document is committed: search is given the version
    between the two, so a save that failed there is started again too, for the file
    the document was made from, whichever file of the upload is named.

    A job that cannot be sent is recorded as a failed save and answered 503, so the
    caller does not follow a save that will never come. A file whose ids are reserved
    for a new version of a guide there is already is a conflict: saving it as a new
    guide would make a live version of that one.
    """
    already = await records.find_by_upload(database, new.source.upload_id)
    if already is not None:
        if await _finished(staging, already.file_id):
            response.status_code = fastapi.status.HTTP_200_OK
            return await _answered(database, already.id)
        # Its save is finished under the ids the file it was made from reserved,
        # whichever file of the upload this request names.
        source = new.source.model_copy(update={"file_id": already.file_id})
        new = new.model_copy(update={"source": source})

    staged, document_id, version_id = await _reserved(staging, new.source)
    upload_id = new.source.upload_id
    if already is None and await _of_another_upload(database, document_id, upload_id):
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail=f"File {new.source.file_id} is being made into a version of "
            f"{document_id}",
        )

    return await _saving(
        staging, submitter, response, staged, _job(new, staged, document_id, version_id)
    )


@router.post(
    "/{document_id}/versions",
    status_code=fastapi.status.HTTP_202_ACCEPTED,
    responses={
        fastapi.status.HTTP_200_OK: {
            "model": schemas.Document,
            "description": "The upload was made into a version already: its document",
        },
        fastapi.status.HTTP_404_NOT_FOUND: {
            "description": "No such document, or no such staged file",
        },
        fastapi.status.HTTP_409_CONFLICT: {
            "description": "The file has not parsed, or is being made into another "
            "document, or the version it replaces is not the latest any more: then "
            "`detail.latestVersionId` names the latest",
        },
        fastapi.status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "The conversion could not be started; try again",
        },
    },
)
async def create_version(  # noqa: PLR0913 - the request and what serves it
    document_id: ids.DocumentId,
    new: schemas.NewVersion,
    database: Database,
    response: fastapi.Response,
    staging: Staging,
    submitter: Submitter,
) -> staging_schemas.StagedDocumentResponse | schemas.Document:
    """Start converting an upload into a new version of a document, and answer where
    to follow it, as `POST /guides` does. The version is the document's newest once it
    is saved, and so live at once.

    The upload's ids are reserved under the document's own id, so the file's staging
    record names the document it is saved into. An upload whose ids are reserved
    under another document, being made into a guide of its own say, is a conflict.
    Submitting the same upload again never starts a second save: once its version is
    recorded and the save marked complete, or its staging record has expired, the
    document is answered (200); until then, the save is finished for the file it was
    started from, whichever file of the upload is named.

    A new version that replaces a version that is not the latest any more is a
    conflict: another version was saved after the maintainer chose this one.
    """
    if await records.find(database, document_id) is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No guide {document_id}",
        )

    saved_from = await records.file_saved_as_version(
        database, document_id, new.source.upload_id
    )
    if saved_from is None:
        await _replacing_the_latest(
            database, document_id, new.replaces_version_id, new.source.upload_id
        )
    elif await _finished(staging, saved_from):
        response.status_code = fastapi.status.HTTP_200_OK
        return await _answered(database, document_id)
    else:
        # Its save is finished under the ids the file it was saved from reserved,
        # whichever file of the upload this request names.
        source = new.source.model_copy(update={"file_id": saved_from})
        new = new.model_copy(update={"source": source})

    staged, reserved_for, version_id = await _reserved(staging, new.source, document_id)
    if reserved_for != document_id:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail=f"File {new.source.file_id} is being made into {reserved_for}",
        )

    job = _job(new, staged, document_id, version_id, new.replaces_version_id)
    return await _saving(staging, submitter, response, staged, job)


@router.post("/source-link-checks")
async def check_source_link(
    check: schemas.SourceLinkCheck,
) -> schemas.CheckedSourceLink:
    """Whether the hub takes a link as where an upload came from, so the details screen
    can say so before the upload is saved."""
    return schemas.CheckedSourceLink.of(check.link)


@router.get("")
async def list_documents(
    database: Database,
    limit: Annotated[int, fastapi.Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[
        ids.DocumentId | None,
        fastapi.Query(description="The `nextCursor` of the page before this one"),
    ] = None,
    scheme: Annotated[list[str] | None, fastapi.Query()] = None,
    system: Annotated[list[str] | None, fastapi.Query()] = None,
    audience: Annotated[list[str] | None, fastapi.Query()] = None,
    guidance_type: Annotated[list[str] | None, fastapi.Query()] = None,
    no_scheme: Annotated[
        bool, fastapi.Query(description="The guides specific to no scheme too")
    ] = False,
    sort: Annotated[
        Literal["updated-newest", "updated-oldest"],
        fastapi.Query(description="By when each guide last changed"),
    ] = "updated-newest",
) -> schemas.DocumentPage:
    """The documents there are, a page at a time, in order of when each last
    changed, with each filter's values and how many guides have each.

    Filters take values from the reference data and can be repeated. `no_scheme`
    chooses the guides specific to no scheme, beside any `scheme`s chosen. Follow
    `nextCursor` for the next page; it is null on the last.
    """
    filters = service.chosen_filters(
        {
            "scheme": scheme,
            "system": system,
            "audience": audience,
            "guidance_type": guidance_type,
        },
        no_scheme=no_scheme,
    )
    try:
        page = await service.list_page(
            database, filters=filters, after=cursor, limit=limit, sort=sort
        )
    except (service.UnknownFilterValueError, records.UnknownCursorError) as refused:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(refused),
        ) from refused

    return schemas.DocumentPage.from_model(page)


@router.get("/{document_id}")
async def read_document(
    document_id: ids.DocumentId, database: Database
) -> schemas.Document:
    """One document: what it is, and every version of it there has been."""
    return await _answered(database, document_id)


@router.get("/{document_id}/links")
async def read_links(
    document_id: ids.DocumentId, database: Database
) -> schemas.GuideLinks:
    """The guide's links to documents and folders in its latest version, in order; none
    for a guide whose links were never recorded."""
    return schemas.GuideLinks.from_models(await links.listed(database, document_id))


@router.put("/{document_id}/links/{link_id}/choice")
async def choose_for_link(
    document_id: ids.DocumentId,
    link_id: str,
    choice: schemas.NewChoice,
    database: Database,
) -> schemas.LinkNow:
    """Send the link, and every other link to its document, or to its folder with its
    words, in every guide, to the guide chosen. Answers where the link goes now."""
    try:
        now = await links.choose(database, document_id, link_id, choice.guide_id)
    except links.NoSuchLinkError as missing:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND, detail=str(missing)
        ) from missing
    except links.NoSuchGuideError as missing:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(missing),
        ) from missing
    except links.MatchedLinkError as matched:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT, detail=str(matched)
        ) from matched
    return schemas.LinkNow.from_model(now)


@router.delete("/{document_id}/links/{link_id}/choice")
async def remove_choice_for_link(
    document_id: ids.DocumentId, link_id: str, database: Database
) -> schemas.LinkNow:
    """Send the link, and every other its choice reached, where it went before the
    choice. Answers where the link goes now."""
    try:
        now = await links.remove_choice(database, document_id, link_id)
    except (links.NoSuchLinkError, links.NoChoiceError) as missing:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND, detail=str(missing)
        ) from missing
    return schemas.LinkNow.from_model(now)


@router.get("/{document_id}/links/{link_id}")
async def read_link(
    document_id: ids.DocumentId, link_id: str, database: Database
) -> schemas.LinkNow:
    """A link to a document or a folder in the guide's latest version, and where it
    goes now."""
    try:
        now = await links.find(database, document_id, link_id)
    except links.NoSuchLinkError as missing:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND, detail=str(missing)
        ) from missing
    return schemas.LinkNow.from_model(now)


@router.get(
    "/{document_id}/content", response_class=fastapi.responses.PlainTextResponse
)
async def read_content(
    document_id: ids.DocumentId,
    database: Database,
    s3_client: S3Client,
) -> str:
    """The Markdown of a document's newest version, as it is stored, but for each link
    to a guide in the hub, which goes to that guide's page (`linked_guides`).

    Answered as it was written rather than re-rendered. What it says about its
    pictures is `../assets/...`, which resolves against the URL this content was read
    from - so a caller that keeps that URL can reach them, and `store.resolved` is
    what turns one into an address.
    """
    version = await records.latest_version(database, document_id)
    if version is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No guide {document_id}",
        )

    content = await run_in_threadpool(
        store.read, version.content_url, s3_client=s3_client
    )
    if content is None:
        # The record points at something that is not there: a version half-deleted,
        # or a bucket emptied under it. Not a 404, which would say the document does
        # not exist when it does.
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
            detail=f"Document {document_id} is recorded but its content is missing",
        )

    markdown = content.decode("utf-8")
    found = await run_in_threadpool(linked_guides.document_links, markdown)
    going = await links.destinations(database, found)
    return linked_guides.pointed_at(
        markdown,
        found,
        [
            None
            if destination is None
            else linked_guides.page_of(
                destination.guide_id, guide_links.link_id(version.id, link.position)
            )
            for link, destination in zip(found, going, strict=True)
        ],
    )


@router.get("/{document_id}/assets/{name}")
async def read_asset(
    document_id: ids.DocumentId,
    name: Annotated[str, fastapi.Path(pattern=ASSET_NAME)],
    s3_client: S3Client,
) -> fastapi.Response:
    """A picture a document's Markdown draws, named as the Markdown names it.

    The Markdown says `../assets/<name>`; this is where `<name>` is fetched from.
    Pictures belong to the document, so every version shares them.
    """
    media_type = mimetypes.guess_type(name)[0]
    if media_type not in ALLOWED_ASSET_MEDIA_TYPES:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND, detail=f"No asset {name}"
        )

    data = await run_in_threadpool(
        service.read_asset, document_id, name, s3_client=s3_client
    )
    if data is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND, detail=f"No asset {name}"
        )

    return fastapi.Response(
        content=data,
        media_type=media_type,
        # Named by the digest of its bytes, so what a name answers never changes.
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def _replacing_the_latest(
    database: pymongo.asynchronous.database.AsyncDatabase,
    document_id: ids.DocumentId,
    replaced: ids.VersionId,
    upload_id: ids.UploadId,
) -> None:
    """Raise a conflict naming the guide's latest version, unless it is `replaced`,
    or made from `upload_id`: this upload's own, committed since it was looked for."""
    latest = await records.latest_version(database, document_id)
    if latest is None or (latest.id != replaced and latest.upload_id != upload_id):
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail={
                "message": f"Version {replaced} is not the latest version of guide "
                f"{document_id}",
                "latestVersionId": None if latest is None else str(latest.id),
            },
        )


async def _finished(staging: staging_store.StagingStore, file_id: ids.FileId) -> bool:
    """Whether the upload's save was marked complete, or its staging record has
    expired, so that no save can be followed or started again."""
    staged = await staging.get(file_id)
    return staged is None or staged.promoted_at is not None


async def _reserved(
    staging: staging_store.StagingStore,
    source: schemas.Source,
    document_id: ids.DocumentId | None = None,
) -> tuple[staging_models.StagedDocument, ids.DocumentId, ids.VersionId]:
    """The upload's staging record, and the document and version ids reserved on it:
    `document_id`, for a new version of it, unless others were reserved before.

    Answers the caller's mistakes as their status codes: a file that was never
    staged (or whose record has expired), a file that is not part of the upload
    named with it, and a file whose parse has not completed.
    """
    staged = await staging.get(source.file_id)
    if staged is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No staged file {source.file_id}: never delivered, or expired",
        )

    # cdp-uploader keys a delivered file by the upload it belongs to, so a file id
    # paired with another upload's id is a mistake, and would record this file
    # against the wrong upload.
    if not staged.path.startswith(f"{source.upload_id}/"):
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_400_BAD_REQUEST,
            detail=f"File {source.file_id} is not part of upload {source.upload_id}",
        )

    if staged.parsing_status != staging_models.ParsingStatus.COMPLETE:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail=f"File {source.file_id} is {staged.parsing_status}, not parsed",
        )

    reserved = await staging.reserve_ids(source.file_id, document_id)
    if reserved is None or reserved.document_id is None or reserved.version_id is None:
        # Expired between reading it and reserving on it.
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No staged file {source.file_id}: never delivered, or expired",
        )

    return reserved, reserved.document_id, reserved.version_id


def _job(
    new: schemas.NewDocument,
    staged: staging_models.StagedDocument,
    document_id: ids.DocumentId,
    version_id: ids.VersionId,
    follows: ids.VersionId | None = None,
) -> conversion.ConversionJob:
    """The job that saves the staged upload as that version of that document, which
    replaces `follows`."""
    return conversion.ConversionJob(
        file_id=staged.file_id,
        source_url=f"s3://{config.get_config().source_docs_s3_bucket}/{staged.path}",
        document_id=document_id,
        version_id=version_id,
        request=new,
        follows=follows,
        trace_id=tracing.ctx_trace_id.get(None),
    )


async def _of_another_upload(
    database: pymongo.asynchronous.database.AsyncDatabase,
    document_id: ids.DocumentId,
    upload_id: ids.UploadId,
) -> bool:
    """Whether `document_id` is a guide there already, made from another upload,
    so the file's ids are reserved for a new version of it. A guide made from
    `upload_id` is this upload's own, committed since it was looked for."""
    found = await records.find(database, document_id)
    return found is not None and found.upload_id != upload_id


async def _saving(
    staging: staging_store.StagingStore,
    submitter: conversion.ConversionSubmitter,
    response: fastapi.Response,
    staged: staging_models.StagedDocument,
    job: conversion.ConversionJob,
) -> staging_schemas.StagedDocumentResponse:
    """Send the job, unless its save is under way or done, and answer the file's
    staging record, which `Location` names too."""
    if await staging.start_saving(staged.file_id):
        await _sent(submitter, staging, job)

    response.headers["Location"] = f"/guides/staging/{staged.file_id}"
    saving = await staging.get(staged.file_id)
    return staging_schemas.StagedDocumentResponse.from_staged_document(saving or staged)


async def _sent(
    submitter: conversion.ConversionSubmitter,
    staging: staging_store.StagingStore,
    job: conversion.ConversionJob,
) -> None:
    """Send the job, or record that it could not be sent and answer 503."""
    try:
        await submitter.submit(job)
    except Exception as unsent:
        logger.exception("Could not send the conversion of file %s", job.file_id)
        await staging.fail_saving(
            job.file_id,
            "The conversion could not be started",
            staging_models.SaveErrorCode.NOT_STARTED,
        )

        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The conversion could not be started; try again",
        ) from unsent
