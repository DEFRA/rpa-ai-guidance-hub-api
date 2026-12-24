"""The `guide_batches` collection: one record per batch, removed by Mongo once it
expires. A converted guide does not need its batch, which only gets it that far.

Importing a batch updates its record at every guide. One with no update for a while has
nothing working on it, as a restart ends an import part way, and is read as failed.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import TYPE_CHECKING

from app.common import mongo_timeouts
from app.guide_batches import ids, models

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pymongo.asynchronous.database

    from app.guidance import ids as guidance_ids

BATCHES = "guide_batches"

STOPPED = models.Problem(
    models.ProblemCode.UNEXPECTED,
    "The import stopped before it finished: upload the zip file again",
)

_STALE_IMPORT = dt.timedelta(minutes=10)


async def ensure_indexes(
    database: pymongo.asynchronous.database.AsyncDatabase,
) -> None:
    await database[BATCHES].create_index("expiresAt", expireAfterSeconds=0)


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def create(
    database: pymongo.asynchronous.database.AsyncDatabase,
    *,
    created_by_id: str,
    created_by_display_name: str | None,
    retention: dt.timedelta,
) -> models.GuideBatch:
    """Record a batch that awaits its zip file."""
    now = dt.datetime.now(tz=dt.UTC)
    batch = models.GuideBatch(
        id=ids.new_batch_id(),
        status=models.BatchStatus.AWAITING_UPLOAD,
        created_by_id=created_by_id,
        created_by_display_name=created_by_display_name,
        created_at=now,
        updated_at=now,
        expires_at=now + retention,
    )

    await database[BATCHES].insert_one(batch.to_document())

    return batch


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def find(
    database: pymongo.asynchronous.database.AsyncDatabase, batch_id: ids.BatchId
) -> models.GuideBatch | None:
    found = await database[BATCHES].find_one({"_id": batch_id})
    if found is None:
        return None

    batch = models.GuideBatch.from_document(found)
    stale = dt.datetime.now(tz=dt.UTC) - batch.updated_at > _STALE_IMPORT
    if batch.status is models.BatchStatus.PROCESSING and stale:
        return dataclasses.replace(
            batch, status=models.BatchStatus.FAILED, problems=(STOPPED,)
        )

    return batch


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def claim(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: ids.BatchId,
    retention: dt.timedelta,
    cdp_file_id: guidance_ids.FileId | None,
) -> bool:
    """Start processing the batch's upload, and keep it for its retention from now.
    Whether this call did: cdp-uploader may call back more than once. `cdp_file_id` is
    its id for the zip file, None unless it delivered exactly one file."""
    now = dt.datetime.now(tz=dt.UTC)
    result = await database[BATCHES].update_one(
        {"_id": batch_id, "status": models.BatchStatus.AWAITING_UPLOAD.value},
        {
            "$set": {
                "status": models.BatchStatus.PROCESSING.value,
                "updatedAt": now,
                "expiresAt": now + retention,
                "cdpFileId": cdp_file_id,
            }
        },
    )

    return bool(result.modified_count)


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def set_guides(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: ids.BatchId,
    guides: Sequence[models.BatchGuide],
) -> None:
    await database[BATCHES].update_one(
        {"_id": batch_id},
        {
            "$set": {
                "guides": [guide.to_document() for guide in guides],
                "updatedAt": dt.datetime.now(tz=dt.UTC),
            }
        },
    )


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def touch(
    database: pymongo.asynchronous.database.AsyncDatabase, batch_id: ids.BatchId
) -> None:
    """Record that the batch is still being imported."""
    await database[BATCHES].update_one(
        {"_id": batch_id}, {"$set": {"updatedAt": dt.datetime.now(tz=dt.UTC)}}
    )


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def finish(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: ids.BatchId,
    problems: Sequence[models.Problem],
) -> None:
    """Record that the batch is ready to convert, or the problems that stop it."""
    status = models.BatchStatus.FAILED if problems else models.BatchStatus.READY
    await database[BATCHES].update_one(
        {"_id": batch_id, "status": models.BatchStatus.PROCESSING.value},
        {
            "$set": {
                "status": status.value,
                "problems": [problem.to_document() for problem in problems],
                "updatedAt": dt.datetime.now(tz=dt.UTC),
            }
        },
    )
