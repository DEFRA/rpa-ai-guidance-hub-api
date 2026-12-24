"""The `guide_batches` collection: one record per batch, removed by Mongo once it
expires. A converted guide does not need its batch, which only gets it that far.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING

from app.common import mongo_timeouts
from app.guide_batches import ids, models

if TYPE_CHECKING:
    import pymongo.asynchronous.database

BATCHES = "guide_batches"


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
    return None if found is None else models.GuideBatch.from_document(found)
