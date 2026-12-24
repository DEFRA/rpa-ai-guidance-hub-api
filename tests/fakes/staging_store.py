"""A fake `store.StagingStore` implementation for testing ports we own (§1.3).

Keeps the same PENDING -> IN_PROGRESS -> {COMPLETE,FAILED} invariant `claim`
promises against the real store: only the first `claim` for a given file_id
returns True. Keyed by file_id since one upload can carry several files, each
claimed and tracked independently.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.guidance.documents.staging import models, store
from app.guidance.parsing import errors
from app.guidance.parsing import models as parsing_models
from app.guidance.parsing import problems as parse_problems


class InMemoryStagingStore(store.StagingStore):
    def __init__(self) -> None:
        self.records: dict[str, models.StagedDocument] = {}

    async def claim(
        self,
        file_id: str,
        path: str,
        *,
        batch_id: uuid.UUID | None = None,
        retention: timedelta | None = None,  # noqa: ARG002 - nothing here expires
    ) -> bool:
        existing = self.records.get(file_id)

        if (
            existing is not None
            and existing.processing.status != models.ProcessingStatus.PENDING
        ):
            return False

        now = datetime.now(UTC)
        if existing is None:
            existing = models.StagedDocument(
                file_id=file_id,
                processing=models.Processing(
                    stage=models.ProcessingStage.PARSE,
                    status=models.ProcessingStatus.PENDING,
                ),
                path=path,
                created_at=now,
                updated_at=now,
                batch_id=batch_id,
            )

        self.records[file_id] = replace(
            existing,
            processing=models.Processing(
                stage=models.ProcessingStage.PARSE,
                status=models.ProcessingStatus.IN_PROGRESS,
            ),
            updated_at=now,
        )
        return True

    async def mark_complete(
        self, file_id: str, info: parsing_models.MinimalDocumentInfo
    ) -> None:
        self.records[file_id] = replace(
            self.records[file_id],
            processing=models.Processing(
                stage=models.ProcessingStage.PARSE,
                status=models.ProcessingStatus.COMPLETE,
            ),
            title=info.title,
            version=info.version,
            last_modified=info.last_modified,
            document_id_link=info.document_id_link,
            updated_at=datetime.now(UTC),
        )

    async def mark_failed(
        self,
        file_id: str,
        reason: str,
        code: errors.ParseErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
    ) -> None:
        self.records[file_id] = replace(
            self.records[file_id],
            processing=models.Processing(
                stage=models.ProcessingStage.PARSE,
                status=models.ProcessingStatus.FAILED,
                error=models.ProcessingFailure(
                    code=models.ProcessingErrorCode(code.value),
                    message=reason,
                    problems=problems,
                ),
            ),
            updated_at=datetime.now(UTC),
        )

    async def get(self, file_id: str) -> models.StagedDocument | None:
        return self.records.get(file_id)

    async def get_many(self, file_ids: list[str]) -> dict[str, models.StagedDocument]:
        return {each: self.records[each] for each in file_ids if each in self.records}
