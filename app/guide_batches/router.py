"""Uploading guides in bulk, over HTTP, for the hub's admins.

The caller is the UI, which enforces `Hub.Admin` and vouches for the user. It creates a
batch, then has cdp-uploader take the batch's zip file, deliver it under the batch's
`s3Path` in the source documents bucket, and call back here.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import TYPE_CHECKING, Annotated, Any

import fastapi

from app import config
from app.admin import tasks
from app.common import mongo, s3
from app.guidance import router as guidance_router
from app.guidance.documents.staging import router as staging_router
from app.guidance.documents.staging import schemas as staging_schemas
from app.guidance.documents.staging import service as staging_service
from app.guidance.documents.staging import store as staging_store
from app.guide_batches import converting, ids, importing, models, records, schemas

if TYPE_CHECKING:
    import pymongo.asynchronous.database

logger = logging.getLogger(__name__)

PREFIX = "/admin/guide-batches"

router = fastapi.APIRouter(prefix=PREFIX, tags=["admin"])
callback_router = fastapi.APIRouter(prefix=PREFIX, tags=["admin"])

Database = Annotated[
    "pymongo.asynchronous.database.AsyncDatabase", fastapi.Depends(mongo.get_db)
]
Staging = Annotated[
    staging_store.StagingStore, fastapi.Depends(staging_router.get_staging_store)
]


def _retention() -> dt.timedelta:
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
        retention=_retention(),
    )


async def _answered(
    batch: models.GuideBatch, staging: staging_store.StagingStore
) -> schemas.BatchResponse:
    staged = await staging.get_many([guide.file_id for guide in batch.guides])
    return schemas.BatchResponse.from_models(batch, staged)


async def _found(
    database: pymongo.asynchronous.database.AsyncDatabase, batch_id: ids.BatchId
) -> models.GuideBatch:
    batch = await records.find(database, batch_id)
    if batch is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No batch {batch_id}: never created, or expired",
        )

    return batch


@router.post("", status_code=fastapi.status.HTTP_201_CREATED)
async def create_batch(
    new: schemas.NewBatch, database: Database, staging: Staging
) -> schemas.BatchResponse:
    """Create a batch that awaits its zip file."""
    batch = await records.create(
        database,
        created_by_id=new.created_by.id,
        created_by_display_name=new.created_by.display_name,
        retention=_retention(),
    )

    return await _answered(batch, staging)


@router.get("/{batch_id}")
async def read_batch(
    batch_id: ids.BatchId, database: Database, staging: Staging
) -> schemas.BatchResponse:
    """How far the batch has got: its guides, and what stops it."""
    return await _answered(await _found(database, batch_id), staging)


@router.post(
    "/{batch_id}/convert",
    status_code=fastapi.status.HTTP_202_ACCEPTED,
    responses={
        fastapi.status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
        fastapi.status.HTTP_409_CONFLICT: {"description": "The batch is not ready"},
    },
)
async def convert_batch(
    batch_id: ids.BatchId,
    request: schemas.ConvertRequest,
    database: Database,
    staging: Staging,
    saving_service: guidance_router.Saving,
) -> schemas.ConvertResponse:
    """Start converting the guides chosen, as new guides or new versions. Each goes live
    once it is converted: follow them on the batch. One that cannot be is refused on
    its own. Converting a guide again never saves it twice."""
    batch = await _found(database, batch_id)
    if batch.status is not models.BatchStatus.READY:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail=f"Batch {batch_id} is {batch.status}, not ready",
        )

    unknown = set(request.file_ids) - {guide.file_id for guide in batch.guides}
    if unknown:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Not in batch {batch_id}: {', '.join(sorted(unknown))}",
        )

    chosen = [guide for guide in batch.guides if guide.file_id in request.file_ids]
    refused = await converting.convert(
        database, saving_service, chosen, request.converted_by
    )

    return schemas.ConvertResponse(
        batch=await _answered(batch, staging),
        refused=[schemas.RefusalResponse.from_model(each) for each in refused],
    )


@callback_router.post(
    "/{batch_id}/callback", status_code=fastapi.status.HTTP_202_ACCEPTED
)
async def handle_callback(
    batch_id: ids.BatchId,
    payload: staging_schemas.UploadCallbackPayload,
    database: Database,
    importer: Annotated[importing.BatchImporter, fastapi.Depends(get_batch_importer)],
) -> fastapi.Response:
    """Take the batch's zip file from cdp-uploader, and import it in the background."""
    batch = await _found(database, batch_id)

    accepted = fastapi.Response(status_code=fastapi.status.HTTP_202_ACCEPTED)
    documents = payload.uploaded_documents()
    cdp_file_id = documents[0].file_id if len(documents) == 1 else None

    if not await records.claim(database, batch_id, _retention(), cdp_file_id):
        logger.info("Ignoring duplicate callback for guide batch %s", batch_id)
        return accepted

    refusal = _refusal(batch, payload)
    if refusal is not None:
        logger.warning("Guide batch %s was refused: %s", batch_id, refusal)
        problem = models.Problem(models.ProblemCode.UPLOAD_REFUSED, refusal)
        await records.finish(database, batch_id, [problem])
        return accepted

    [zip_file] = documents
    tasks.start(importer.run, batch_id, zip_file.s3_key)

    return accepted


def _refusal(
    batch: models.GuideBatch, payload: staging_schemas.UploadCallbackPayload
) -> str | None:
    """Why the upload is not the batch's zip file, if it is not."""
    rejected = payload.rejected_error_codes()
    if rejected:
        return f"The file was refused when it was scanned ({rejected[0]})"

    documents = payload.uploaded_documents()
    if len(documents) != 1:
        return f"Upload one zip file, not {len(documents)}"

    # The callback is not authenticated: one for this batch cannot name another's file.
    if not documents[0].s3_key.startswith(f"{batch.s3_path}/"):
        return "The file was not delivered to the batch's folder"

    return None
