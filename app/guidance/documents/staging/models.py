from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.guidance import ids
from app.guidance.parsing import errors, problems


class ParsingStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETE = "complete"
    FAILED = "failed"


class SaveErrorCode(StrEnum):
    """The reason a save failed."""

    # The upload could not be parsed after all: the same values as ParseErrorCode.
    NOT_A_ZIP = "not_a_zip"
    NOT_AN_OFFICE_PACKAGE = "not_an_office_package"
    NOT_A_WORD_DOCUMENT = "not_a_word_document"
    MALFORMED_XML = "malformed_xml"
    UNSUPPORTED_CONTENT = "unsupported_content"
    # The source named is not an upload, or is not there.
    SOURCE_REFUSED = "source_refused"
    SOURCE_MISSING = "source_missing"
    # The version id belongs to another document, or its version was replaced first.
    MISFILED_VERSION = "misfiled_version"
    OVERTAKEN_VERSION = "overtaken_version"
    # The version before's content, needed to carry its sections' ids, is gone.
    CONTENT_MISSING = "content_missing"
    # Search refused the version.
    INDEX_REFUSED = "index_refused"
    # The conversion's job could not be sent to its queue.
    NOT_STARTED = "not_started"
    # Anything else, once SQS has no delivery left to try.
    UNEXPECTED = "unexpected"


class SavingStatus(StrEnum):
    """How far saving the document this file converts into has got.

    None on a record means no save has been started.
    """

    IN_PROGRESS = "in_progress"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass(frozen=True)
class UploadedDocument:
    """A file cdp-uploader has scanned and delivered: what it is called, and where."""

    file_id: ids.FileId
    s3_key: str


@dataclass(frozen=True)
class StagedDocument:
    file_id: ids.FileId
    parsing_status: ParsingStatus
    path: str
    created_at: datetime
    updated_at: datetime
    title: str | None = None
    version: str | None = None
    last_modified: datetime | None = None
    # The link to the document by its SharePoint Document ID, if the file has one.
    document_id_link: str | None = None
    parse_error: str | None = None
    # Why, as a code: set with `parse_error`.
    parse_error_code: errors.ParseErrorCode | None = None
    # What the parse found wrong, each with where it is: set when it fails.
    parse_problems: tuple[problems.Problem, ...] = ()
    # The ids a document made from this file is stored under, reserved the first
    # time it is created and reused by every attempt after (see store.reserve_ids).
    document_id: ids.DocumentId | None = None
    version_id: ids.VersionId | None = None
    # When the document made from this file was committed (see store.promote).
    promoted_at: datetime | None = None
    # Saving that document: started once (see store.start_saving), counted in steps -
    # one write per picture and one for the Markdown - and finished or failed.
    saving_status: SavingStatus | None = None
    save_steps_completed: int | None = None
    save_steps_total: int | None = None
    save_error: str | None = None
    save_error_code: SaveErrorCode | None = None
    # As `parse_problems`, for a conversion that fails on what the upload's check
    # should have caught.
    save_problems: tuple[problems.Problem, ...] = ()

    def to_document(self) -> dict[str, Any]:
        return {
            "_id": self.file_id,
            "parsing_status": self.parsing_status.value,
            "path": self.path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "title": self.title,
            "version": self.version,
            "last_modified": self.last_modified,
            "document_id_link": self.document_id_link,
            "parse_error": self.parse_error,
            "parse_error_code": _value(self.parse_error_code),
            "parse_problems": [
                problem.to_document() for problem in self.parse_problems
            ],
            "document_id": self.document_id,
            "version_id": self.version_id,
            "promoted_at": self.promoted_at,
            "saving_status": self.saving_status.value if self.saving_status else None,
            "save_steps_completed": self.save_steps_completed,
            "save_steps_total": self.save_steps_total,
            "save_error": self.save_error,
            "save_error_code": _value(self.save_error_code),
            "save_problems": [problem.to_document() for problem in self.save_problems],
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

        return cls(
            file_id=document["_id"],
            parsing_status=ParsingStatus(document["parsing_status"]),
            path=document["path"],
            created_at=created_at,
            updated_at=updated_at,
            title=document.get("title", None),
            version=document.get("version", None),
            last_modified=last_modified,
            document_id_link=document.get("document_id_link", None),
            parse_error=document.get("parse_error", None),
            parse_error_code=_code(errors.ParseErrorCode, document),
            parse_problems=_problems(document.get("parse_problems")),
            document_id=document.get("document_id", None),
            version_id=document.get("version_id", None),
            promoted_at=promoted_at,
            saving_status=(
                SavingStatus(document["saving_status"])
                if document.get("saving_status")
                else None
            ),
            save_steps_completed=document.get("save_steps_completed"),
            save_steps_total=document.get("save_steps_total"),
            save_error=document.get("save_error"),
            save_error_code=_code(SaveErrorCode, document, "save_error_code"),
            save_problems=_problems(document.get("save_problems")),
        )


def _value(code: StrEnum | None) -> str | None:
    return code.value if code else None


def _code[Code: StrEnum](
    kind: type[Code], document: Mapping[str, Any], key: str = "parse_error_code"
) -> Code | None:
    """A record's code; None for one with none, or written before codes were kept."""
    value = document.get(key)
    return kind(value) if value else None


def _problems(
    documents: list[Mapping[str, Any]] | None,
) -> tuple[problems.Problem, ...]:
    """A record's problems; none for a record written before they were kept."""
    return tuple(problems.Problem.from_document(problem) for problem in documents or [])
