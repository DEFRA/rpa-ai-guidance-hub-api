from __future__ import annotations

import asyncio
import time
from logging import getLogger
from typing import Any

from app.guidance import ids
from app.guidance.documents.staging import models, store, upload_metrics
from app.guidance.parsing import errors, parser

logger = getLogger(__name__)


class StagingService:
    def __init__(
        self,
        staging_store: store.StagingStore,
        bucket_name: str,
        s3_client: Any,
    ) -> None:
        self._store = staging_store
        self._bucket = bucket_name
        self._s3 = s3_client

    async def handle_callback(self, document: models.UploadedDocument) -> bool:
        return await self._store.claim(document.file_id, document.s3_key)

    async def validate_and_parse(self, document: models.UploadedDocument) -> None:
        started = time.perf_counter()

        try:
            outcome = await self._parse(document)
        except Exception:
            # Nothing marks the file's record, which stays in progress: counted, so
            # that an upload left unchecked is not only a line in the log.
            upload_metrics.parsed(upload_metrics.Parse.ERROR)
            raise

        elapsed = (time.perf_counter() - started) * 1000

        upload_metrics.parsed(outcome)

        if outcome is upload_metrics.Parse.PARSED:
            upload_metrics.parse_duration(elapsed)

    async def _parse(self, document: models.UploadedDocument) -> upload_metrics.Parse:
        """Whether the file is a Word document the hub can show, recorded on its
        staging record."""
        doc_bytes = await self._get_object_bytes(document)

        try:
            # Full parse is run for validation alone; its output isn't persisted
            # here (see ticket notes on the future managed-document decision).
            # Both this and parse_minimal below only ever fail via the same
            # open-the-package check, so a corrupted file is caught here and
            # parse_minimal below is never reached for one.
            await asyncio.to_thread(parser.parse_docx, doc_bytes)

        except errors.UnsupportedContentError as exc:
            logger.warning("File %s has unsupported content: %s", document.file_id, exc)

            for problem in exc.problems:
                upload_metrics.problem(problem, upload_metrics.Stage.UPLOAD)

            await self._store.mark_failed(
                document.file_id, str(exc), exc.code, exc.problems
            )

            return upload_metrics.Parse.UNSUPPORTED

        except errors.DocumentParseError as exc:
            logger.warning("Failed to validate file %s: %s", document.file_id, exc)
            await self._store.mark_failed(document.file_id, str(exc), exc.code)

            return upload_metrics.Parse.INVALID

        info = await asyncio.to_thread(parser.parse_minimal, doc_bytes)
        await self._store.mark_complete(document.file_id, info)

        return upload_metrics.Parse.PARSED

    async def get_staged_doc(self, file_id: ids.FileId) -> models.StagedDocument | None:
        return await self._store.get(file_id)

    async def _get_object_bytes(self, document: models.UploadedDocument) -> bytes:
        def _fetch() -> bytes:
            response = self._s3.get_object(
                Bucket=self._bucket,
                Key=document.s3_key,
            )

            return response["Body"].read()  # type: ignore[no-any-return]

        return await asyncio.to_thread(_fetch)
