from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated, Any

import pydantic
from pydantic import alias_generators

from app.guidance import ids
from app.guidance.documents.staging import models
from app.guidance.parsing import problems

logger = logging.getLogger(__name__)

# The only fileStatus a completed scan lands on - cdp-uploader's "clean and
# copied to the destination bucket" answer. Only these files carry an s3Key;
# rejected ones (virus, wrong type...) and anything else have no S3 object.
_FILE_STATUS_COMPLETE = "complete"
_REJECTED = "rejected"
_COMPLETE_TAG = "complete"
_UNFINISHED_TAG = "unfinished"


class CompletedFile(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="ignore")

    file_id: ids.FileId = pydantic.Field(validation_alias="fileId")
    s3_key: str = pydantic.Field(validation_alias="s3Key", min_length=1)


class UnfinishedFile(pydantic.BaseModel):
    """A file that has no S3 object: rejected (see `error_code`) or pending."""

    model_config = pydantic.ConfigDict(extra="ignore")

    file_id: ids.FileId = pydantic.Field(validation_alias="fileId")
    file_status: str | None = pydantic.Field(
        default=None, validation_alias="fileStatus"
    )
    error_code: str | None = pydantic.Field(default=None, validation_alias="errorCode")


def _file_tag(value: Any) -> str:
    status = value.get("fileStatus") if isinstance(value, dict) else value.file_status
    return _COMPLETE_TAG if status == _FILE_STATUS_COMPLETE else _UNFINISHED_TAG


# s3Key is required exactly when fileStatus is "complete".
UploadedFile = Annotated[
    Annotated[CompletedFile, pydantic.Tag(_COMPLETE_TAG)]
    | Annotated[UnfinishedFile, pydantic.Tag(_UNFINISHED_TAG)],
    pydantic.Discriminator(_file_tag),
]
_UPLOADED_FILE = pydantic.TypeAdapter(UploadedFile)


class UploadCallbackPayload(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="ignore")

    upload_status: str = pydantic.Field(validation_alias="uploadStatus")
    form: dict[str, Any] = pydantic.Field(default_factory=dict)
    _files: list[CompletedFile | UnfinishedFile] = pydantic.PrivateAttr(
        default_factory=list
    )

    @pydantic.model_validator(mode="after")
    def _parse_files(self) -> UploadCallbackPayload:
        """Validate every file entry up front, so a bad one is a 422."""
        for value in self.form.values():
            entries = value if isinstance(value, list) else [value]

            self._files.extend(
                _UPLOADED_FILE.validate_python(entry)
                for entry in entries
                if isinstance(entry, dict) and "fileId" in entry
            )

        return self

    def uploaded_documents(self) -> list[models.UploadedDocument]:
        for file in self._files:
            if isinstance(file, UnfinishedFile):
                logger.info(
                    "Skipping file %s with status %s (error code %s)",
                    file.file_id,
                    file.file_status,
                    file.error_code,
                )

        return [
            models.UploadedDocument(file_id=file.file_id, s3_key=file.s3_key)
            for file in self._files
            if isinstance(file, CompletedFile)
        ]

    def rejected_error_codes(self) -> list[str | None]:
        """The error code of each file cdp-uploader refused, None for one with none."""
        return [
            file.error_code
            for file in self._files
            if isinstance(file, UnfinishedFile) and file.file_status == _REJECTED
        ]


class LocationResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    section_number: str
    section_heading: str
    excerpt: str | None = None
    count: int


class ProblemResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    code: problems.ProblemCode
    severity: problems.Severity
    locations: list[LocationResponse]
    details: dict[str, str | int]

    @classmethod
    def from_problem(cls, problem: problems.Problem) -> ProblemResponse:
        return cls(
            code=problem.code,
            severity=problem.severity,
            locations=[
                LocationResponse(
                    section_number=location.section_number,
                    section_heading=location.section_heading,
                    excerpt=location.excerpt,
                    count=location.count,
                )
                for location in problem.locations
            ],
            details=dict(problem.details),
        )


class ProcessingStepsResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    completed: int
    # None until the save has read the file, and so knows how many there are.
    total: int | None = None


class ProcessingErrorResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    code: models.ProcessingErrorCode
    message: str
    # What was found wrong in the file, and where. Empty for any other failure.
    problems: list[ProblemResponse]

    @classmethod
    def from_failure(cls, failure: models.ProcessingFailure) -> ProcessingErrorResponse:
        return cls(
            code=failure.code,
            message=failure.message,
            problems=[
                ProblemResponse.from_problem(problem) for problem in failure.problems
            ],
        )


class ProcessingResponse(pydantic.BaseModel):
    """The stage a file is at, and how far that has got: `complete` means ready to
    submit at `parse`, and saved at `save`."""

    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    stage: models.ProcessingStage
    status: models.ProcessingStatus
    # Set once a save starts: how many of its writes are done, out of how many.
    steps: ProcessingStepsResponse | None = None
    error: ProcessingErrorResponse | None = None

    @classmethod
    def from_processing(cls, processing: models.Processing) -> ProcessingResponse:
        steps = processing.steps
        error = processing.error

        return cls(
            stage=processing.stage,
            status=processing.status,
            steps=(
                ProcessingStepsResponse(completed=steps.completed, total=steps.total)
                if steps
                else None
            ),
            error=ProcessingErrorResponse.from_failure(error) if error else None,
        )


class StagedDocumentResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(
        alias_generator=alias_generators.to_camel, populate_by_name=True
    )

    file_id: ids.FileId
    processing: ProcessingResponse
    title: str | None = None
    version: str | None = None
    last_modified: datetime | None = None
    # The link to the document by its SharePoint Document ID, if the file has one.
    document_id_link: str | None = None
    # The document this file was converted into, and when it was committed: set
    # once the conversion finishes, so a caller that gave up waiting on POST
    # /guides can tell whether it finished anyway.
    document_id: ids.DocumentId | None = None
    promoted_at: datetime | None = None

    @classmethod
    def from_staged_document(
        cls, staged_document: models.StagedDocument
    ) -> StagedDocumentResponse:
        return cls(
            file_id=staged_document.file_id,
            processing=ProcessingResponse.from_processing(staged_document.processing),
            title=staged_document.title,
            version=staged_document.version,
            last_modified=staged_document.last_modified,
            document_id_link=staged_document.document_id_link,
            document_id=staged_document.document_id,
            promoted_at=staged_document.promoted_at,
        )
