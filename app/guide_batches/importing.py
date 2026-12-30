"""Unpacking a batch's zip file and staging each of its documents, in the background.

Everything about the batch is checked before anything is staged. Each document is then
stored as cdp-uploader would have delivered it, and checked as one uploaded on its own
is. If any is refused, none of the batch can be converted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
from typing import IO, TYPE_CHECKING, Any

import botocore.exceptions

from app.guidance.documents.staging import models as staging_models
from app.guide_batches import bundle, errors, matching, models, store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import pymongo.asynchronous.database

    from app.guidance import ids as guidance_ids
    from app.guidance.documents.staging import service as staging_service
    from app.guidance.documents.staging import store as staging_store
    from app.guide_batches import manifest

logger = logging.getLogger(__name__)

# How often a batch being imported, or waiting to be, is marked as such: well within the
# time after which the store reads it as stopped.
UPDATE_SECONDS = 60.0

# What S3 answers for an object that is not there, when asked only for its details.
_NOT_FOUND = "404"
_FILE_ID_METADATA = "fileid"

# One import at a time in each process, as parsing shares it with requests.
IMPORT_LOCK = asyncio.Lock()


def _problem_in_staged_document(
    guide: models.BatchGuide, staged: staging_models.StagedDocument
) -> models.Problem | None:
    error = staged.processing.error

    if error is None:
        return None

    return models.Problem(
        models.ProblemCode.UNSUPPORTED_DOCUMENT, error.message, guide.file
    )


async def _touch_repeatedly(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: guidance_ids.FileId,
) -> None:
    while True:
        await asyncio.sleep(UPDATE_SECONDS)

        try:
            await store.touch(database, batch_id)
        except Exception:
            logger.exception("Could not update guide batch %s", batch_id)


@contextlib.asynccontextmanager
async def _keep_updated(
    database: pymongo.asynchronous.database.AsyncDatabase,
    batch_id: guidance_ids.FileId,
) -> AsyncIterator[None]:
    updates = asyncio.create_task(_touch_repeatedly(database, batch_id))

    try:
        yield
    finally:
        updates.cancel()
        await asyncio.gather(updates, return_exceptions=True)


class BatchImporter:
    def __init__(  # noqa: PLR0913 - what it works with
        self,
        database: pymongo.asynchronous.database.AsyncDatabase,
        staging: staging_store.StagingStore,
        checking: staging_service.StagingService,
        *,
        s3_client: Any,
        bucket: str,
    ) -> None:
        self._database = database
        self._staging = staging
        self._checking = checking
        self._s3 = s3_client
        self._bucket = bucket

    async def was_delivered(self, zip_file: staging_models.UploadedDocument) -> bool:
        """Whether cdp-uploader put this file at this key: it gives each object it
        delivers the file's id, and delivers only those that passed its scan."""
        try:
            found = await asyncio.to_thread(
                self._s3.head_object, Bucket=self._bucket, Key=zip_file.s3_key
            )
        except botocore.exceptions.ClientError as error:
            if error.response["Error"]["Code"] == _NOT_FOUND:
                return False

            raise

        return bool(found["Metadata"].get(_FILE_ID_METADATA) == zip_file.file_id)

    async def run(self, batch: models.GuideBatch, s3_key: str) -> None:
        """Import the zip file at `s3_key`, once any import before it is done, and record
        what stopped it, if anything."""
        batch_id = batch.file_id

        try:
            async with _keep_updated(self._database, batch_id), IMPORT_LOCK:
                problems = await self._import_zip_file(batch, s3_key)
        except errors.RefusedBundleError as refused:
            problems = list(refused.problems)
        except Exception:
            logger.exception("Could not import guide batch %s", batch_id)
            problems = [store.STOPPED]

        logger.info("Guide batch %s imported: %d problems", batch_id, len(problems))
        await store.finish(self._database, batch_id, problems)

    async def _import_zip_file(
        self, batch: models.GuideBatch, s3_key: str
    ) -> list[models.Problem]:
        found = await asyncio.to_thread(
            self._s3.head_object, Bucket=self._bucket, Key=s3_key
        )
        bundle.refuse_if_zip_too_large(found["ContentLength"])

        with await asyncio.to_thread(tempfile.TemporaryFile) as file:
            await asyncio.to_thread(
                self._s3.download_fileobj, self._bucket, s3_key, file
            )

            return await self._check_and_stage_guides(batch, file)

    async def _check_and_stage_guides(
        self, batch: models.GuideBatch, file: IO[bytes]
    ) -> list[models.Problem]:
        opened = await asyncio.to_thread(bundle.open_bundle, file)
        guides, problems = await matching.match_guides(self._database, opened.guides)

        if problems:
            return problems

        await store.set_guides(self._database, batch.file_id, guides)

        # One at a time: parsing is heavy, and requests share this process.
        for listed, guide in zip(opened.guides, guides, strict=True):
            await self._stage_guide(batch, opened, listed, guide)

        return await self._problems_in_staged_documents(guides)

    async def _stage_guide(
        self,
        batch: models.GuideBatch,
        opened: bundle.Bundle,
        listed: manifest.GuideDetails,
        guide: models.BatchGuide,
    ) -> None:
        document = staging_models.UploadedDocument(
            file_id=guide.file_id, s3_key=f"{guide.upload_id}/{guide.file_id}"
        )

        await asyncio.to_thread(self._upload_document, opened, listed, document)

        await self._staging.claim(
            document.file_id,
            document.s3_key,
            batch_id=batch.file_id,
            expires_at=batch.expires_at,
        )

        await self._checking.validate_and_parse(document)

    def _upload_document(
        self,
        opened: bundle.Bundle,
        listed: manifest.GuideDetails,
        document: staging_models.UploadedDocument,
    ) -> None:
        """Put the document in the bucket. Its content is let go of on return, as the
        check that follows reads its own copy."""
        self._s3.put_object(
            Bucket=self._bucket, Key=document.s3_key, Body=opened.read(listed)
        )

    async def _problems_in_staged_documents(
        self, guides: Sequence[models.BatchGuide]
    ) -> list[models.Problem]:
        staged = await self._staging.get_many([guide.file_id for guide in guides])
        found = (
            _problem_in_staged_document(guide, staged[guide.file_id])
            for guide in guides
        )

        return [problem for problem in found if problem is not None]
