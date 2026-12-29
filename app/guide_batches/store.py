"""The `guide_batches` collection: one record per batch, removed by Mongo once it
expires. A converted guide does not need its batch, which only gets it that far.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pymongo.errors

from app.common import mongo_timeouts
from app.guide_batches import models

if TYPE_CHECKING:
    import pymongo.asynchronous.database

    from app.guidance import ids as guidance_ids

BATCHES = "guide_batches"


async def ensure_indexes(
    database: pymongo.asynchronous.database.AsyncDatabase,
) -> None:
    await database[BATCHES].create_index("expiresAt", expireAfterSeconds=0)


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def claim(
    database: pymongo.asynchronous.database.AsyncDatabase,
    file_id: guidance_ids.FileId,
    *,
    retention: dt.timedelta,
) -> bool:
    """Record a batch for an uploaded zip file. False if it has one already, as
    cdp-uploader can call back more than once."""
    now = dt.datetime.now(tz=dt.UTC)
    batch = models.GuideBatch(
        file_id=file_id,
        status=models.BatchStatus.PROCESSING,
        created_at=now,
        updated_at=now,
        expires_at=now + retention,
    )

    try:
        await database[BATCHES].insert_one(batch.to_document())
    except pymongo.errors.DuplicateKeyError:
        return False

    return True


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def find(
    database: pymongo.asynchronous.database.AsyncDatabase,
    file_id: guidance_ids.FileId,
) -> models.GuideBatch | None:
    """The batch, unless it has expired."""
    found = await database[BATCHES].find_one({"_id": file_id, **_not_expired()})
    return None if found is None else models.GuideBatch.from_document(found)


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def list_batches(
    database: pymongo.asynchronous.database.AsyncDatabase,
) -> list[models.BatchSummary]:
    """Every batch that has not expired, newest first."""
    cursor = await database[BATCHES].aggregate(
        [
            {"$match": _not_expired()},
            {"$sort": {"createdAt": -1, "_id": 1}},
            {
                "$project": {
                    "status": True,
                    "createdAt": True,
                    "expiresAt": True,
                    "guideCount": {"$size": "$guides"},
                    "problemCount": {"$size": "$problems"},
                }
            },
        ]
    )
    return [models.BatchSummary.from_document(found) async for found in cursor]


def _not_expired() -> dict[str, Any]:
    """Mongo removes expired batches in the background, so some are still there."""
    return {"expiresAt": {"$gt": dt.datetime.now(tz=dt.UTC)}}
