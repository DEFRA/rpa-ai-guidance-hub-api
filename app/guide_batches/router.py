"""Following guides uploaded in bulk, over HTTP, for the hub's admins.

The caller is the UI, which enforces `Hub.Admin`. It has cdp-uploader take one zip file,
and follows the batch by the id cdp-uploader gave that file, as it does a guide uploaded
on its own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import fastapi

from app.common import mongo
from app.guidance import ids as guidance_ids
from app.guidance.documents.staging import router as staging_router
from app.guidance.documents.staging import store as staging_store
from app.guide_batches import schemas, store

if TYPE_CHECKING:
    import pymongo.asynchronous.database

router = fastapi.APIRouter(prefix="/guides/staging/batches", tags=["admin"])

Database = Annotated[
    "pymongo.asynchronous.database.AsyncDatabase", fastapi.Depends(mongo.get_db)
]
Staging = Annotated[
    staging_store.StagingStore, fastapi.Depends(staging_router.get_staging_store)
]


@router.get("")
async def list_batches(database: Database) -> schemas.BatchesResponse:
    """The batches that have not expired, newest first, without their guides."""
    return schemas.BatchesResponse.from_models(await store.list_batches(database))


@router.get("/{file_id}")
async def read_batch(
    file_id: Annotated[
        guidance_ids.FileId,
        fastapi.Path(
            description="The `fileId` of the uploaded zip file, from cdp-uploader's "
            "status for the upload. Not the `uploadId`, nor the `fileId` of a guide in "
            "the zip file"
        ),
    ],
    database: Database,
    staging: Staging,
) -> schemas.BatchResponse:
    """Read one batch of guides, which is keyed by the file id of the zip file they
    were uploaded in."""
    batch = await store.find(database, file_id)
    if batch is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No batch {file_id}: not uploaded yet, or expired",
        )

    staged = await staging.get_many([guide.file_id for guide in batch.guides])

    return schemas.BatchResponse.from_models(batch, staged)
