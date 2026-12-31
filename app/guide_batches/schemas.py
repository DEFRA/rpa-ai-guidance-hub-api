"""The shapes a batch of guides takes over HTTP, in camelCase on the wire."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping
from typing import Any

import pydantic
from pydantic import alias_generators

from app.guidance import ids as guidance_ids
from app.guidance import schemas as guidance_schemas
from app.guidance.documents.staging import models as staging_models
from app.guidance.documents.staging import schemas as staging_schemas
from app.guide_batches import converting, models


class ProblemResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    code: models.ProblemCode
    message: str
    file: str | None = pydantic.Field(description="The file it is about, if one")
    field: str | None = pydantic.Field(
        description="The manifest's detail it is about, if one"
    )

    @classmethod
    def from_model(cls, problem: models.Problem) -> ProblemResponse:
        return cls(
            code=problem.code,
            message=problem.message,
            file=problem.file,
            field=problem.field,
        )


class ReplacedVersionResponse(pydantic.BaseModel):
    """The guide the document is a new version of, as it was when they were matched."""

    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    guide_id: guidance_ids.DocumentId
    version_id: guidance_ids.VersionId
    title: str | None
    version_number: str | None

    @classmethod
    def from_model(cls, replaced: models.ReplacedVersion) -> ReplacedVersionResponse:
        return cls(
            guide_id=replaced.document_id,
            version_id=replaced.version_id,
            title=replaced.title,
            version_number=replaced.version_number,
        )


class BatchGuideResponse(pydantic.BaseModel):
    """One guide of the batch, named by its `fileId`. `processing` is its file's, as
    `GET /guides/staging/{file_id}` answers it: null until the file is staged, and once
    its staging record has expired."""

    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    file_id: guidance_ids.FileId
    file: str
    title: str | None = pydantic.Field(
        description="The manifest's, else the one read from the document"
    )
    version_number: str
    source_link: str
    metadata: dict[str, Any]
    action: models.GuideAction
    replaces: ReplacedVersionResponse | None
    processing: staging_schemas.ProcessingResponse | None
    guide_id: guidance_ids.DocumentId | None = pydantic.Field(
        description="The guide it was saved as, once it is converted"
    )

    @classmethod
    def from_models(
        cls,
        guide: models.BatchGuide,
        staged: staging_models.StagedDocument | None,
    ) -> BatchGuideResponse:
        replaces = guide.replaces
        processing = None
        title, guide_id = guide.title, None

        if staged is not None:
            processing = staging_schemas.ProcessingResponse.from_processing(
                staged.processing
            )

            title = title or staged.title
            guide_id = staged.document_id if staged.promoted_at else None

        return cls(
            file_id=guide.file_id,
            file=guide.file,
            title=title,
            version_number=guide.version_number,
            source_link=guide.source_link,
            metadata=dict(guide.metadata),
            action=guide.action,
            replaces=(
                None
                if replaces is None
                else ReplacedVersionResponse.from_model(replaces)
            ),
            processing=processing,
            guide_id=guide_id,
        )


class BatchResponse(pydantic.BaseModel):
    """A batch, named by its zip file's `fileId`: `ready` when every guide can be
    converted, `failed` when `problems` stop it, and then none can."""

    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    file_id: guidance_ids.FileId = pydantic.Field(
        description="The uploaded zip file's, which the batch is keyed by"
    )
    status: models.BatchStatus
    created_at: dt.datetime
    expires_at: dt.datetime
    guides: list[BatchGuideResponse]
    problems: list[ProblemResponse]

    @classmethod
    def from_models(
        cls,
        batch: models.GuideBatch,
        staged: Mapping[guidance_ids.FileId, staging_models.StagedDocument],
    ) -> BatchResponse:
        return cls(
            file_id=batch.file_id,
            status=batch.status,
            created_at=batch.created_at,
            expires_at=batch.expires_at,
            guides=[
                BatchGuideResponse.from_models(guide, staged.get(guide.file_id))
                for guide in batch.guides
            ],
            problems=[ProblemResponse.from_model(each) for each in batch.problems],
        )


class BatchSummaryResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    file_id: guidance_ids.FileId = pydantic.Field(
        description="The uploaded zip file's, which the batch is keyed by"
    )
    status: models.BatchStatus
    created_at: dt.datetime
    expires_at: dt.datetime
    guide_count: int
    problem_count: int

    @classmethod
    def from_model(cls, batch: models.BatchSummary) -> BatchSummaryResponse:
        return cls(
            file_id=batch.file_id,
            status=batch.status,
            created_at=batch.created_at,
            expires_at=batch.expires_at,
            guide_count=batch.guide_count,
            problem_count=batch.problem_count,
        )


class BatchesResponse(pydantic.BaseModel):
    """The batches that have not expired, newest first."""

    batches: list[BatchSummaryResponse]

    @classmethod
    def from_models(cls, batches: Iterable[models.BatchSummary]) -> BatchesResponse:
        return cls(batches=[BatchSummaryResponse.from_model(each) for each in batches])


class ConvertRequest(pydantic.BaseModel):
    """The guides chosen from the batch, by `fileId`, and who chose them, who is
    recorded as each version's creator."""

    file_ids: list[guidance_ids.FileId] = pydantic.Field(alias="fileIds", min_length=1)
    converted_by: guidance_schemas.Person = pydantic.Field(alias="convertedBy")

    model_config = pydantic.ConfigDict(extra="forbid")


class RefusalResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    file_id: guidance_ids.FileId
    reason: converting.RefusalReason
    message: str

    @classmethod
    def from_model(cls, refusal: converting.Refusal) -> RefusalResponse:
        return cls(
            file_id=refusal.file_id, reason=refusal.reason, message=refusal.message
        )


class ConvertResponse(pydantic.BaseModel):
    """The batch, whose guides' `processing` says how far each save has got, and the
    guides that were not converted."""

    batch: BatchResponse
    refused: list[RefusalResponse]
