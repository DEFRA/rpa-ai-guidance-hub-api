from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol

import pymongo.asynchronous.database
import pymongo.errors

from app.common import mongo_timeouts
from app.guidance import ids
from app.guidance.documents.staging import models as staging_models
from app.guidance.parsing import errors
from app.guidance.parsing import models as parsing_models
from app.guidance.parsing import problems as parse_problems

COLLECTION_NAME = "document_staging"

# A save under way updates its record at every step, and the longest wait in a healthy
# one is a message's visibility timeout between deliveries, two minutes. One with no
# update for this long has nothing working on it: its job never reached the queue, or
# its failure could not be recorded. If one still does, a second job is safe to repeat.
_STALE_SAVE = timedelta(minutes=10)


class StagingStore(Protocol):
    async def claim(self, file_id: ids.FileId, path: str) -> bool: ...

    async def mark_complete(
        self, file_id: ids.FileId, info: parsing_models.MinimalDocumentInfo
    ) -> None: ...

    async def mark_failed(
        self,
        file_id: ids.FileId,
        reason: str,
        code: errors.ParseErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
    ) -> None: ...

    async def get(
        self, file_id: ids.FileId
    ) -> staging_models.StagedDocument | None: ...

    async def reserve_ids(
        self, file_id: ids.FileId, document_id: ids.DocumentId | None = None
    ) -> staging_models.StagedDocument | None: ...

    async def promote(self, file_id: ids.FileId) -> None: ...

    async def start_saving(self, file_id: ids.FileId) -> bool: ...

    async def record_save_progress(
        self, file_id: ids.FileId, completed: int, total: int
    ) -> None: ...

    async def fail_saving(
        self,
        file_id: ids.FileId,
        reason: str,
        code: staging_models.SaveErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
    ) -> None: ...


class MongoStagingStore:
    def __init__(
        self, db: pymongo.asynchronous.database.AsyncDatabase, retention_seconds: int
    ) -> None:
        self._collection = db[COLLECTION_NAME]
        self._retention_seconds = retention_seconds

    async def ensure_indexes(self) -> None:
        await self._collection.create_index("expires_at", expireAfterSeconds=0)

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def claim(self, file_id: ids.FileId, path: str) -> bool:
        now = datetime.now(UTC)

        try:
            await self._collection.update_one(
                {
                    "_id": file_id,
                    "parsing_status": staging_models.ParsingStatus.PENDING.value,
                },
                {
                    "$set": {
                        "parsing_status": staging_models.ParsingStatus.IN_PROGRESS.value,
                        "updated_at": now,
                        "expires_at": now + timedelta(seconds=self._retention_seconds),
                    },
                    "$setOnInsert": {"path": path, "created_at": now},
                },
                upsert=True,
            )
        except pymongo.errors.DuplicateKeyError:
            return False

        return True

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def mark_complete(
        self, file_id: ids.FileId, info: parsing_models.MinimalDocumentInfo
    ) -> None:
        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "parsing_status": staging_models.ParsingStatus.COMPLETE.value,
                    "title": info.title,
                    "version": info.version,
                    "last_modified": info.last_modified,
                    "document_id_link": info.document_id_link,
                    "updated_at": datetime.now(UTC),
                }
            },
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def mark_failed(
        self,
        file_id: ids.FileId,
        reason: str,
        code: errors.ParseErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
    ) -> None:
        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "parsing_status": staging_models.ParsingStatus.FAILED.value,
                    "parse_error": reason,
                    "parse_error_code": code.value,
                    "parse_problems": [problem.to_document() for problem in problems],
                    "updated_at": datetime.now(UTC),
                }
            },
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def get(self, file_id: ids.FileId) -> staging_models.StagedDocument | None:
        document = await self._collection.find_one({"_id": file_id})

        if document is None:
            return None

        return staging_models.StagedDocument.from_document(document)

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def reserve_ids(
        self, file_id: ids.FileId, document_id: ids.DocumentId | None = None
    ) -> staging_models.StagedDocument | None:
        """Reserve the ids a document made from this file is stored under:
        `document_id` for a new version of a document there already, else a new one,
        and a new version id.

        The first call for a parsed file reserves them; every later call, including one
        racing it, gets the same pair back, whatever `document_id` it names. Set only where none are set yet, in one
        update, so whichever request lands first decides and the rest read its ids:
        that is what lets a retried or repeated submission finish one document
        rather than start another.

        Returns:
            The staged document with its ids, or None if the file is not staged (or
            has expired) or its parse is not complete.
        """
        await self._collection.update_one(
            {
                "_id": file_id,
                "parsing_status": staging_models.ParsingStatus.COMPLETE.value,
                "document_id": {"$exists": False},
            },
            {
                "$set": {
                    "document_id": document_id or ids.new_document_id(),
                    "version_id": ids.new_version_id(),
                    "updated_at": datetime.now(UTC),
                }
            },
        )

        staged = await self.get(file_id)
        if (
            staged is None
            or staged.parsing_status != staging_models.ParsingStatus.COMPLETE
            or staged.document_id is None
        ):
            return None

        return staged

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def promote(self, file_id: ids.FileId) -> None:
        """Record that the document made from this file has been committed.

        The file has been promoted from staging to a document under the ids reserved
        on this record. Marked rather than removed: the record still answers for the
        upload until it expires, and "ids reserved but not promoted" is what an
        attempt that never committed looks like. Promoting a file whose record has
        already gone is not an error.
        """
        now = datetime.now(UTC)
        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "promoted_at": now,
                    "saving_status": staging_models.SavingStatus.COMPLETE.value,
                    "save_error": None,
                    "save_error_code": None,
                    "save_problems": [],
                    "updated_at": now,
                }
            },
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def start_saving(self, file_id: ids.FileId) -> bool:
        """Start saving the document this file converts into, unless it is already
        being saved or has been.

        One update, so of two requests racing to start it exactly one does. A save
        that failed can be started again, and so can one with no recent update: its
        ids are reserved, so the second attempt finishes the same document. The record
        is kept for its retention again from here, so it outlasts the save.

        Returns:
            True if this call started the save; False if one is under way and
            recently updated, or finished, or the file is not staged with its ids
            reserved.
        """
        now = datetime.now(UTC)
        in_progress = staging_models.SavingStatus.IN_PROGRESS.value
        result = await self._collection.update_one(
            {
                "_id": file_id,
                "document_id": {"$exists": True},
                "$or": [
                    {
                        "saving_status": {
                            "$nin": [
                                in_progress,
                                staging_models.SavingStatus.COMPLETE.value,
                            ]
                        }
                    },
                    {
                        "saving_status": in_progress,
                        "updated_at": {"$lt": now - _STALE_SAVE},
                    },
                ],
            },
            {
                "$set": {
                    "saving_status": in_progress,
                    "save_steps_completed": 0,
                    "save_steps_total": None,
                    "save_error": None,
                    "save_error_code": None,
                    "save_problems": [],
                    "updated_at": now,
                    "expires_at": now + timedelta(seconds=self._retention_seconds),
                }
            },
        )
        return bool(result.modified_count)

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def record_save_progress(
        self, file_id: ids.FileId, completed: int, total: int
    ) -> None:
        """Record how many of the save's steps are done, out of how many."""
        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "save_steps_completed": completed,
                    "save_steps_total": total,
                    "updated_at": datetime.now(UTC),
                }
            },
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def fail_saving(
        self,
        file_id: ids.FileId,
        reason: str,
        code: staging_models.SaveErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
    ) -> None:
        """Record that the save failed, and why. It can be started again.

        A save already complete stays so: its document exists, whatever an overlapping
        delivery of the same message then does.
        """
        await self._collection.update_one(
            {
                "_id": file_id,
                "saving_status": {"$ne": staging_models.SavingStatus.COMPLETE.value},
            },
            {
                "$set": {
                    "saving_status": staging_models.SavingStatus.FAILED.value,
                    "save_error": reason,
                    "save_error_code": code.value,
                    "save_problems": [problem.to_document() for problem in problems],
                    "updated_at": datetime.now(UTC),
                }
            },
        )
