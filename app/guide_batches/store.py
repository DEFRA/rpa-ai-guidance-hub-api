"""The `guide_batches` collection: one record per batch, removed by Mongo once it
expires. A converted guide does not need its batch, which only gets it that far.

Importing a batch updates its record every minute. One with no update for a while has
nothing working on it, as a restart ends an import part way, and is read as failed.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import TYPE_CHECKING, Any

import pymongo.errors

from app.common import mongo_timeouts
from app.guide_batches import models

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
async def claim(
    database: pymongo.asynchronous.database.AsyncDatabase,
    file_id: guidance_ids.FileId,
    *,
    retention: dt.timedelta,
) -> models.GuideBatch | None:
    """Record a batch for an uploaded zip file. None if it has one already, as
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
        return None

    return batch


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def find(
    database: pymongo.asynchronous.database.AsyncDatabase,
    file_id: guidance_ids.FileId,
) -> models.GuideBatch | None:
    """The batch, unless it has expired."""
    found = await database[BATCHES].find_one({"_id": file_id, **_not_expired()})
    if found is None:
        return None

    return _fail_batch_if_stopped(models.GuideBatch.from_document(found))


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
                    "updatedAt": True,
                    "expiresAt": True,
                    "guideCount": {"$size": "$guides"},
                    "problemCount": {"$size": "$problems"},
                }
            },
        ]
    )
    batches = [models.BatchSummary.from_document(found) async for found in cursor]

    return [_fail_summary_if_stopped(batch) for batch in batches]


def _not_expired() -> dict[str, Any]:
    """Mongo removes expired batches in the background, so some are still there."""
    return {"expiresAt": {"$gt": dt.datetime.now(tz=dt.UTC)}}


def _import_has_stopped(batch: models.GuideBatch | models.BatchSummary) -> bool:
    """Whether the batch's import ended without finishing."""
    if batch.status is not models.BatchStatus.PROCESSING:
        return False

    return dt.datetime.now(tz=dt.UTC) - batch.updated_at > _STALE_IMPORT


def _fail_batch_if_stopped(batch: models.GuideBatch) -> models.GuideBatch:
    if not _import_has_stopped(batch):
        return batch

    return dataclasses.replace(
        batch, status=models.BatchStatus.FAILED, problems=(STOPPED,)
    )


def _fail_summary_if_stopped(batch: models.BatchSummary) -> models.BatchSummary:
    if not _import_has_stopped(batch):
        return batch

    return dataclasses.replace(batch, status=models.BatchStatus.FAILED, problem_count=1)


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def set_guides(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: guidance_ids.FileId,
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
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: guidance_ids.FileId,
) -> None:
    """Record that the batch is still being imported."""
    await database[BATCHES].update_one(
        {"_id": batch_id}, {"$set": {"updatedAt": dt.datetime.now(tz=dt.UTC)}}
    )


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def finish(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: guidance_ids.FileId,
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
