"""Uploading guides in bulk, over HTTP, for the hub's admins.

The caller is the UI, which enforces `Hub.Admin` and vouches for the user. It creates a
batch, then has cdp-uploader take the batch's zip file.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Annotated

import fastapi

from app import config
from app.common import mongo
from app.guidance.documents.staging import router as staging_router
from app.guidance.documents.staging import store as staging_store
from app.guide_batches import ids, models, records, schemas

if TYPE_CHECKING:
    import pymongo.asynchronous.database

router = fastapi.APIRouter(prefix="/admin/guide-batches", tags=["admin"])

Database = Annotated[
    "pymongo.asynchronous.database.AsyncDatabase", fastapi.Depends(mongo.get_db)
]
Staging = Annotated[
    staging_store.StagingStore, fastapi.Depends(staging_router.get_staging_store)
]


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
        retention=dt.timedelta(
            seconds=config.get_config().guide_batch_retention_seconds
        ),
    )

    return await _answered(batch, staging)


@router.get("/{batch_id}")
async def read_batch(
    batch_id: ids.BatchId, database: Database, staging: Staging
) -> schemas.BatchResponse:
    """How far the batch has got: its guides, and what stops it."""
    return await _answered(await _found(database, batch_id), staging)
