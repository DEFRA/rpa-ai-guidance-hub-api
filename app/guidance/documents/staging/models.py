from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.guidance import ids
from app.guidance.parsing import problems


class ProcessingStage(StrEnum):
    PARSE = "parse"
    SAVE = "save"


class ProcessingStatus(StrEnum):
    """How far the stage a file is at has got."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETE = "complete"
    FAILED = "failed"


class ProcessingErrorCode(StrEnum):
    # These have the same values as ParseErrorCode, which either stage records them from.
    NOT_A_ZIP = "not_a_zip"
    NOT_AN_OFFICE_PACKAGE = "not_an_office_package"
    NOT_A_WORD_DOCUMENT = "not_a_word_document"
    MALFORMED_XML = "malformed_xml"
    UNSUPPORTED_CONTENT = "unsupported_content"

    SOURCE_REFUSED = "source_refused"
    SOURCE_MISSING = "source_missing"
    MISFILED_VERSION = "misfiled_version"
    OVERTAKEN_VERSION = "overtaken_version"
    CONTENT_MISSING = "content_missing"
    INDEX_REFUSED = "index_refused"
    NOT_STARTED = "not_started"

    # Any other failure, recorded once SQS has no delivery left to try, or one recorded
    # before failures had codes.
    UNEXPECTED = "unexpected"


@dataclass(frozen=True)
class UploadedDocument:
    """A file in the source documents bucket, delivered by cdp-uploader or unpacked from
    a batch's zip file: what it is called, and where."""

    file_id: ids.FileId
    s3_key: str


@dataclass(frozen=True)
class ProcessingSteps:
    """A save's steps: one write per picture and one for the Markdown."""

    completed: int
    # None until the save has read the file, and so knows how many there are.
    total: int | None = None

    def to_document(self) -> dict[str, Any]:
        return {"completed": self.completed, "total": self.total}

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> ProcessingSteps:
        return cls(completed=document["completed"], total=document["total"])


@dataclass(frozen=True)
class ProcessingFailure:
    """Why a stage failed, with the problems found in the file, if those are why."""

    code: ProcessingErrorCode
    message: str
    problems: tuple[problems.Problem, ...] = ()

    def to_document(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "problems": [problem.to_document() for problem in self.problems],
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> ProcessingFailure:
        return cls(
            code=ProcessingErrorCode(document["code"]),
            message=document["message"],
            problems=tuple(
                problems.Problem.from_document(problem)
                for problem in document["problems"]
            ),
        )


@dataclass(frozen=True)
class Processing:
    """The stage a file is at. It is parsed, then saved as a document once a user
    submits it, so being at the save stage means its parse completed."""

    stage: ProcessingStage
    status: ProcessingStatus
    steps: ProcessingSteps | None = None
    error: ProcessingFailure | None = None

    @property
    def is_parsed(self) -> bool:
        return (
            self.stage == ProcessingStage.SAVE
            or self.status == ProcessingStatus.COMPLETE
        )

    def to_document(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "status": self.status.value,
            "steps": self.steps.to_document() if self.steps else None,
            "error": self.error.to_document() if self.error else None,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Processing:
        steps = document.get("steps")
        error = document.get("error")

        return cls(
            stage=ProcessingStage(document["stage"]),
            status=ProcessingStatus(document["status"]),
            steps=ProcessingSteps.from_document(steps) if steps else None,
            error=ProcessingFailure.from_document(error) if error else None,
        )

    @classmethod
    def from_legacy_document(cls, document: Mapping[str, Any]) -> Processing:
        """Read a staging record written before `processing` was kept, which has a
        status, and an error with no code, for each stage."""
        saving_status = document.get("saving_status")
        if saving_status is None:
            stage, status = ProcessingStage.PARSE, document["parsing_status"]
            message = document.get("parse_error")
        else:
            stage, status = ProcessingStage.SAVE, saving_status
            message = document.get("save_error")

        completed = document.get("save_steps_completed")

        return cls(
            stage=stage,
            status=ProcessingStatus(status),
            steps=(
                ProcessingSteps(completed, document.get("save_steps_total"))
                if completed is not None
                else None
            ),
            error=(
                ProcessingFailure(ProcessingErrorCode.UNEXPECTED, message)
                if message is not None
                else None
            ),
        )


@dataclass(frozen=True)
class StagedDocument:
    file_id: ids.FileId
    processing: Processing
    path: str
    created_at: datetime
    updated_at: datetime
    title: str | None = None
    version: str | None = None
    last_modified: datetime | None = None
    # The link to the document by its SharePoint Document ID, if the file has one.
    document_id_link: str | None = None
    # The ids a document made from this file is stored under, reserved the first
    # time it is created and reused by every attempt after (see store.reserve_ids).
    document_id: ids.DocumentId | None = None
    version_id: ids.VersionId | None = None
    # When the document made from this file was committed (see store.promote).
    promoted_at: datetime | None = None
    # The zip file of the batch it was uploaded in, if not uploaded on its own.
    batch_id: ids.FileId | None = None

    @property
    def upload_id(self) -> ids.UploadId | None:
        """The upload the file belongs to, which its path names as
        `<upload id>/<file id>`. None for a path that is not this file's."""
        upload_id, _, file_id = self.path.partition("/")

        if not upload_id or file_id != self.file_id:
            return None

        return ids.UploadId(upload_id)

    def to_document(self) -> dict[str, Any]:
        return {
            "_id": self.file_id,
            "processing": self.processing.to_document(),
            "path": self.path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "title": self.title,
            "version": self.version,
            "last_modified": self.last_modified,
            "document_id_link": self.document_id_link,
            "document_id": self.document_id,
            "version_id": self.version_id,
            "promoted_at": self.promoted_at,
            "batch_id": self.batch_id,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> StagedDocument:
        created_at = document["created_at"]
        if isinstance(created_at, datetime) and created_at.tzinfo is None:
            created_at = created_at.replace(
                tzinfo=datetime.now().astimezone().tzinfo or UTC
            )
            created_at = created_at.astimezone(UTC)

        updated_at = document["updated_at"]
        if isinstance(updated_at, datetime) and updated_at.tzinfo is None:
            updated_at = updated_at.replace(
                tzinfo=datetime.now().astimezone().tzinfo or UTC
            )
            updated_at = updated_at.astimezone(UTC)

        promoted_at = document.get("promoted_at", None)
        if isinstance(promoted_at, datetime) and promoted_at.tzinfo is None:
            promoted_at = promoted_at.replace(tzinfo=UTC)

        last_modified = document.get("last_modified", None)
        if isinstance(last_modified, datetime) and last_modified.tzinfo is None:
            last_modified = last_modified.replace(tzinfo=UTC)

        processing = (
            Processing.from_document(document["processing"])
            if "processing" in document
            else Processing.from_legacy_document(document)
        )

        return cls(
            file_id=document["_id"],
            processing=processing,
            path=document["path"],
            created_at=created_at,
            updated_at=updated_at,
            title=document.get("title", None),
            version=document.get("version", None),
            last_modified=last_modified,
            document_id_link=document.get("document_id_link", None),
            document_id=document.get("document_id", None),
            version_id=document.get("version_id", None),
            promoted_at=promoted_at,
            batch_id=document.get("batch_id", None),
        )
