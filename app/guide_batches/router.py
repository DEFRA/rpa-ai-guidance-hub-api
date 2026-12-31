"""Uploading guides in bulk, over HTTP, for the hub's admins.

The caller is the UI, which enforces `Hub.Admin`. It has cdp-uploader take one zip file,
deliver it to the source documents bucket, and call back here. The UI then follows the
batch by the id cdp-uploader gave that file, as it does a guide uploaded on its own.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import TYPE_CHECKING, Annotated, Any

import fastapi

from app import config
from app.admin import tasks
from app.common import mongo, s3
from app.guidance import ids as guidance_ids
from app.guidance import router as guidance_router
from app.guidance.documents.staging import router as staging_router
from app.guidance.documents.staging import schemas as staging_schemas
from app.guidance.documents.staging import service as staging_service
from app.guidance.documents.staging import store as staging_store
from app.guide_batches import converting, importing, models, schemas, store

if TYPE_CHECKING:
    import pymongo.asynchronous.database

    from app.guidance.documents.staging import models as staging_models

logger = logging.getLogger(__name__)

PREFIX = "/guides/staging/batches"

router = fastapi.APIRouter(prefix=PREFIX, tags=["admin"])
callback_router = fastapi.APIRouter(prefix=PREFIX, tags=["admin"])

Database = Annotated[
    "pymongo.asynchronous.database.AsyncDatabase", fastapi.Depends(mongo.get_db)
]
Staging = Annotated[
    staging_store.StagingStore, fastapi.Depends(staging_router.get_staging_store)
]
ZipFileId = Annotated[
    guidance_ids.FileId,
    fastapi.Path(
        description="The `fileId` of the uploaded zip file, from cdp-uploader's "
        "status for the upload. Not the `uploadId`, nor the `fileId` of a guide in "
        "the zip file"
    ),
]


def _batch_retention() -> dt.timedelta:
    return dt.timedelta(seconds=config.get_config().guide_batch_retention_seconds)


def get_batch_importer(
    database: Database,
    staging: Staging,
    checking: Annotated[
        staging_service.StagingService,
        fastapi.Depends(staging_router.get_staging_service),
    ],
    s3_client: Annotated[Any, fastapi.Depends(s3.get_s3_client)],
) -> importing.BatchImporter:
    return importing.BatchImporter(
        database,
        staging,
        checking,
        s3_client=s3_client,
        bucket=config.get_config().source_docs_s3_bucket,
    )


async def _start_import_once(
    database: pymongo.asynchronous.database.AsyncDatabase,
    importer: importing.BatchImporter,
    zip_file: staging_models.UploadedDocument,
) -> None:
    batch = await store.claim(database, zip_file.file_id, retention=_batch_retention())

    if batch is None:
        logger.info("Ignoring duplicate callback for guide batch %s", zip_file.file_id)
        return

    tasks.start(importer.run, batch, zip_file.s3_key)


async def _answered(
    batch: models.GuideBatch, staging: staging_store.StagingStore
) -> schemas.BatchResponse:
    staged = await staging.get_many([guide.file_id for guide in batch.guides])
    return schemas.BatchResponse.from_models(batch, staged)


async def _found(
    database: pymongo.asynchronous.database.AsyncDatabase,
    file_id: guidance_ids.FileId,
) -> models.GuideBatch:
    batch = await store.find(database, file_id)
    if batch is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No batch {file_id}: not uploaded yet, or expired",
        )

    return batch


@router.get("")
async def list_batches(database: Database) -> schemas.BatchesResponse:
    """The batches that have not expired, newest first, without their guides."""
    return schemas.BatchesResponse.from_models(await store.list_batches(database))


@router.get("/{file_id}")
async def read_batch(
    file_id: ZipFileId, database: Database, staging: Staging
) -> schemas.BatchResponse:
    """Read one batch of guides, which is keyed by the file id of the zip file they
    were uploaded in."""
    return await _answered(await _found(database, file_id), staging)


@router.post(
    "/{file_id}/conversions",
    status_code=fastapi.status.HTTP_202_ACCEPTED,
    responses={
        fastapi.status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
        fastapi.status.HTTP_409_CONFLICT: {"description": "The batch is not ready"},
    },
)
async def convert_batch(
    file_id: ZipFileId,
    request: schemas.ConvertRequest,
    database: Database,
    staging: Staging,
    saving_service: guidance_router.Saving,
) -> schemas.ConvertResponse:
    """Start converting the guides chosen, as new guides or new versions. Each goes live
    once it is converted: follow them on the batch. One that cannot be is refused on
    its own. Converting a guide again never saves it twice."""
    batch = await _found(database, file_id)
    if batch.status is not models.BatchStatus.READY:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail=f"Batch {file_id} is {batch.status}, not ready",
        )

    unknown = set(request.file_ids) - {guide.file_id for guide in batch.guides}
    if unknown:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Not in batch {file_id}: {', '.join(sorted(unknown))}",
        )

    chosen = [guide for guide in batch.guides if guide.file_id in request.file_ids]
    refused = await converting.convert(
        database, saving_service, batch.file_id, chosen, request.converted_by
    )

    return schemas.ConvertResponse(
        batch=await _answered(batch, staging),
        refused=[schemas.RefusalResponse.from_model(each) for each in refused],
    )


@callback_router.post(
    "/callback",
    status_code=fastapi.status.HTTP_202_ACCEPTED,
    response_class=fastapi.Response,
    responses={
        fastapi.status.HTTP_202_ACCEPTED: {
            "description": "The import has started, or had already",
        },
        fastapi.status.HTTP_204_NO_CONTENT: {
            "description": "No file was delivered, so there is nothing to import",
        },
    },
)
async def handle_callback(
    payload: staging_schemas.UploadCallbackPayload,
    database: Database,
    importer: Annotated[importing.BatchImporter, fastapi.Depends(get_batch_importer)],
) -> fastapi.Response:
    """Take a zip file from cdp-uploader, and import it in the background. One that was
    refused makes no batch: cdp-uploader's own status says why."""
    zip_files = payload.uploaded_documents()

    if not zip_files:
        logger.info("Guide batch callback named no completed file")
        return fastapi.Response(status_code=fastapi.status.HTTP_204_NO_CONTENT)

    for zip_file in zip_files:
        await _start_import_once(database, importer, zip_file)

    return fastapi.Response(status_code=fastapi.status.HTTP_202_ACCEPTED)
