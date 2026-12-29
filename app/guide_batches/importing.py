"""Unpacking a batch's zip file and staging each of its documents, in the background.

Everything about the batch is checked before anything is staged. Each document is then
stored as cdp-uploader would have delivered it, and checked as one uploaded on its own
is. If any is refused, none of the batch can be converted.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from typing import IO, TYPE_CHECKING, Any

from app.guidance.documents.staging import models as staging_models
from app.guide_batches import bundle, matching, models, store

if TYPE_CHECKING:
    import datetime as dt

    import pymongo.asynchronous.database

    from app.guidance import ids as guidance_ids
    from app.guidance.documents.staging import service as staging_service
    from app.guidance.documents.staging import store as staging_store
    from app.guide_batches import manifest

logger = logging.getLogger(__name__)


class BatchImporter:
    def __init__(  # noqa: PLR0913 - what it works with
        self,
        database: pymongo.asynchronous.database.AsyncDatabase,
        staging: staging_store.StagingStore,
        checking: staging_service.StagingService,
        *,
        s3_client: Any,
        bucket: str,
        retention: dt.timedelta,
    ) -> None:
        self._database = database
        self._staging = staging
        self._checking = checking
        self._s3 = s3_client
        self._bucket = bucket
        self._retention = retention

    async def run(self, batch_id: guidance_ids.FileId, s3_key: str) -> None:
        """Import the zip file at `s3_key`, and record what stopped it, if anything."""
        try:
            problems = await self._import(batch_id, s3_key)
        except Exception:
            logger.exception("Could not import guide batch %s", batch_id)
            problems = [store.STOPPED]

        logger.info("Guide batch %s imported: %d problems", batch_id, len(problems))
        await store.finish(self._database, batch_id, problems)

    async def _import(
        self, batch_id: guidance_ids.FileId, s3_key: str
    ) -> list[models.Problem]:
        with tempfile.TemporaryFile() as file:
            await asyncio.to_thread(
                self._s3.download_fileobj, self._bucket, s3_key, file
            )

            return await self._stage_all(batch_id, file)

    async def _stage_all(
        self, batch_id: guidance_ids.FileId, file: IO[bytes]
    ) -> list[models.Problem]:
        try:
            opened = await asyncio.to_thread(bundle.opened, file)
        except bundle.RefusedBundleError as refused:
            return list(refused.problems)

        guides, problems = await matching.matched(self._database, opened.guides)
        if problems:
            return problems

        await store.set_guides(self._database, batch_id, guides)

        # One at a time: parsing is heavy, and requests share this process.
        for listed, guide in zip(opened.guides, guides, strict=True):
            document = staging_models.UploadedDocument(
                file_id=guide.file_id, s3_key=f"{guide.upload_id}/{guide.file_id}"
            )

            await asyncio.to_thread(self._deliver, opened, listed, document)
            await self._stage(batch_id, document)
            await store.touch(self._database, batch_id)

        return await self._unsupported(guides)

    def _deliver(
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

    async def _stage(
        self,
        batch_id: guidance_ids.FileId,
        document: staging_models.UploadedDocument,
    ) -> None:
        await self._staging.claim(
            document.file_id,
            document.s3_key,
            batch_id=batch_id,
            retention=self._retention,
        )

        await self._checking.validate_and_parse(document)

    async def _unsupported(
        self, guides: list[models.BatchGuide]
    ) -> list[models.Problem]:
        staged = await self._staging.get_many([guide.file_id for guide in guides])
        problems = []

        for guide in guides:
            error = staged[guide.file_id].processing.error
            if error is not None:
                problems.append(
                    models.Problem(
                        models.ProblemCode.UNSUPPORTED_DOCUMENT,
                        error.message,
                        guide.file,
                    )
                )

        return problems
