from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import pymongo.asynchronous.database
import pymongo.errors

from app.common import mongo_timeouts
from app.guidance import errors as guidance_errors
from app.guidance import ids
from app.guidance.documents.staging import models as staging_models
from app.guidance.parsing import errors
from app.guidance.parsing import models as parsing_models
from app.guidance.parsing import problems as parse_problems

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

COLLECTION_NAME = "document_staging"

_STAGE = "processing.stage"
_STATUS = "processing.status"

# The canonical source link of the new guide being made from the file.
_CLAIMED_LINK = "claimed_link"

_EXISTS = "$exists"

# A save under way updates its record at every step, and the longest wait in a healthy
# one is a message's visibility timeout between deliveries, two minutes. One with no
# update for this long has nothing working on it: its job never reached the queue, or
# its failure could not be recorded. If one still does, a second job is safe to repeat.
_STALE_SAVE = timedelta(minutes=10)


class StagingStore(Protocol):
    async def claim(
        self,
        file_id: ids.FileId,
        path: str,
        *,
        batch_id: ids.FileId | None = None,
        expires_at: datetime | None = None,
    ) -> bool: ...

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

    async def get_many(
        self, file_ids: Sequence[ids.FileId]
    ) -> dict[ids.FileId, staging_models.StagedDocument]: ...

    async def claimed_links(self, links: Collection[str]) -> set[str]: ...

    async def reserve_ids(
        self, file_id: ids.FileId, document_id: ids.DocumentId | None = None
    ) -> staging_models.StagedDocument | None: ...

    async def promote(self, file_id: ids.FileId) -> None: ...

    async def start_saving(
        self, file_id: ids.FileId, *, claimed_link: str | None = None
    ) -> bool: ...

    async def record_save_progress(
        self, file_id: ids.FileId, completed: int, total: int
    ) -> None: ...

    async def fail_saving(
        self,
        file_id: ids.FileId,
        reason: str,
        code: staging_models.ProcessingErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
        *,
        committed: bool = False,
    ) -> None: ...


class MongoStagingStore:
    def __init__(
        self, db: pymongo.asynchronous.database.AsyncDatabase, retention_seconds: int
    ) -> None:
        self._collection = db[COLLECTION_NAME]
        self._retention_seconds = retention_seconds

    async def ensure_indexes(self) -> None:
        await self._collection.create_index("expires_at", expireAfterSeconds=0)
        await self._collection.create_index(
            _CLAIMED_LINK,
            unique=True,
            partialFilterExpression={_CLAIMED_LINK: {_EXISTS: True}},
        )

    async def _upgrade(self, file_id: ids.FileId) -> None:
        """Give a record written before `processing` was kept its equivalent, so that
        an update can match on it and set parts of it. `updated_at` is left alone, as
        it says whether a save is stale."""
        not_upgraded = {"_id": file_id, "processing": {_EXISTS: False}}
        document = await self._collection.find_one(not_upgraded)

        if document is None:
            return

        processing = staging_models.Processing.from_legacy_document(document)
        await self._collection.update_one(
            not_upgraded, {"$set": {"processing": processing.to_document()}}
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def claim(
        self,
        file_id: ids.FileId,
        path: str,
        *,
        batch_id: ids.FileId | None = None,
        expires_at: datetime | None = None,
    ) -> bool:
        """Stage the file, unless it is staged already, until `expires_at` if given,
        else for the store's retention. Names the batch it was uploaded in, if any."""
        now = datetime.now(UTC)
        expiry = expires_at or now + timedelta(seconds=self._retention_seconds)
        batch = {} if batch_id is None else {"batch_id": batch_id}

        try:
            await self._collection.update_one(
                {
                    "_id": file_id,
                    _STATUS: staging_models.ProcessingStatus.PENDING.value,
                },
                {
                    "$set": {
                        _STAGE: staging_models.ProcessingStage.PARSE.value,
                        _STATUS: staging_models.ProcessingStatus.IN_PROGRESS.value,
                        "updated_at": now,
                        "expires_at": expiry,
                    },
                    "$setOnInsert": {"path": path, "created_at": now, **batch},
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
                    _STATUS: staging_models.ProcessingStatus.COMPLETE.value,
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
        processing = staging_models.Processing(
            stage=staging_models.ProcessingStage.PARSE,
            status=staging_models.ProcessingStatus.FAILED,
            error=staging_models.ProcessingFailure(
                code=staging_models.ProcessingErrorCode(code.value),
                message=reason,
                problems=problems,
            ),
        )

        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "processing": processing.to_document(),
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

    @mongo_timeouts.mongo(mongo_timeouts.STANDARD)
    async def get_many(
        self, file_ids: Sequence[ids.FileId]
    ) -> dict[ids.FileId, staging_models.StagedDocument]:
        """The staged documents of those of `file_ids` that have one."""
        if not file_ids:
            return {}

        cursor = self._collection.find({"_id": {"$in": list(file_ids)}})
        return {
            document["_id"]: staging_models.StagedDocument.from_document(document)
            async for document in cursor
        }

    @mongo_timeouts.mongo(mongo_timeouts.STANDARD)
    async def claimed_links(self, links: Collection[str]) -> set[str]:
        """Those of `links`, canonical source links, that a save has claimed."""
        cursor = self._collection.find(
            {_CLAIMED_LINK: {"$in": list(links)}}, {_CLAIMED_LINK: True}
        )

        return {document[_CLAIMED_LINK] async for document in cursor}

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
        await self._upgrade(file_id)

        await self._collection.update_one(
            {
                "_id": file_id,
                _STAGE: staging_models.ProcessingStage.PARSE.value,
                _STATUS: staging_models.ProcessingStatus.COMPLETE.value,
                "document_id": {_EXISTS: False},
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
            or not staged.processing.is_parsed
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
        await self._upgrade(file_id)

        now = datetime.now(UTC)
        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "promoted_at": now,
                    _STAGE: staging_models.ProcessingStage.SAVE.value,
                    _STATUS: staging_models.ProcessingStatus.COMPLETE.value,
                    "processing.error": None,
                    "updated_at": now,
                }
            },
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def start_saving(
        self, file_id: ids.FileId, *, claimed_link: str | None = None
    ) -> bool:
        """Start saving the document this file converts into, unless it is already
        being saved or has been.

        One update, so of two requests racing to start it exactly one does. A save
        that failed can be started again, and so can one with no recent update: its
        ids are reserved, so the second attempt finishes the same document. The record
        is kept for its retention again from here, so it outlasts the save.

        `claimed_link` is claimed in the same update, so that no other file's save can
        claim it. The claim goes when the save fails before its document is committed,
        or the record expires. A save whose document is committed keeps it, finished or
        not, for a request that looked for its guide just before it was there.

        Returns:
            True if this call started the save; False if one is under way and
            recently updated, or finished, or the file is not staged with its ids
            reserved.

        Raises:
            guidance_errors.LinkClaimedError: if another file has claimed the link.
        """
        await self._upgrade(file_id)

        now = datetime.now(UTC)
        save = staging_models.ProcessingStage.SAVE.value
        started = staging_models.Processing(
            stage=staging_models.ProcessingStage.SAVE,
            status=staging_models.ProcessingStatus.IN_PROGRESS,
            steps=staging_models.ProcessingSteps(completed=0),
        )
        claim = {} if claimed_link is None else {_CLAIMED_LINK: claimed_link}

        try:
            result = await self._collection.update_one(
                {
                    "_id": file_id,
                    "document_id": {_EXISTS: True},
                    "$or": [
                        {_STAGE: staging_models.ProcessingStage.PARSE.value},
                        {
                            _STAGE: save,
                            _STATUS: staging_models.ProcessingStatus.FAILED.value,
                        },
                        {
                            _STAGE: save,
                            _STATUS: staging_models.ProcessingStatus.IN_PROGRESS.value,
                            "updated_at": {"$lt": now - _STALE_SAVE},
                        },
                    ],
                },
                {
                    "$set": {
                        "processing": started.to_document(),
                        "updated_at": now,
                        **claim,
                    },
                    # A file of a batch may be kept for longer already.
                    "$max": {
                        "expires_at": now + timedelta(seconds=self._retention_seconds)
                    },
                },
            )
        except pymongo.errors.DuplicateKeyError as clash:
            message = "Another upload with this source link is being made into a guide"
            raise guidance_errors.LinkClaimedError(message) from clash

        return bool(result.modified_count)

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def record_save_progress(
        self, file_id: ids.FileId, completed: int, total: int
    ) -> None:
        """Record how many of the save's steps are done, out of how many."""
        await self._upgrade(file_id)

        steps = staging_models.ProcessingSteps(completed=completed, total=total)

        await self._collection.update_one(
            {"_id": file_id},
            {
                "$set": {
                    "processing.steps": steps.to_document(),
                    "updated_at": datetime.now(UTC),
                }
            },
        )

    @mongo_timeouts.mongo(mongo_timeouts.FAST)
    async def fail_saving(
        self,
        file_id: ids.FileId,
        reason: str,
        code: staging_models.ProcessingErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
        *,
        committed: bool = False,
    ) -> None:
        """Record that the save failed, and why. It can be started again, and so can
        another file's that claims the same link, unless this one's document is
        `committed`: then the claim is kept (see `start_saving`).

        A save already complete stays so: its document exists, whatever an overlapping
        delivery of the same message then does.
        """
        await self._upgrade(file_id)

        save = staging_models.ProcessingStage.SAVE.value
        failure = staging_models.ProcessingFailure(
            code=code, message=reason, problems=problems
        )
        release = {} if committed else {"$unset": {_CLAIMED_LINK: ""}}

        await self._collection.update_one(
            {
                "_id": file_id,
                "$nor": [
                    {
                        _STAGE: save,
                        _STATUS: staging_models.ProcessingStatus.COMPLETE.value,
                    }
                ],
            },
            {
                "$set": {
                    _STAGE: save,
                    _STATUS: staging_models.ProcessingStatus.FAILED.value,
                    "processing.error": failure.to_document(),
                    "updated_at": datetime.now(UTC),
                },
                **release,
            },
        )
