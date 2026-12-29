"""A batch of guides, uploaded as one zip file with a manifest of their details.

A batch is known by the id cdp-uploader gave its zip file. It keeps what the manifest
said of each guide, and what stopped the batch. How far each guide has got is on its
file's staging record, as for a guide uploaded on its own.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
from collections.abc import Mapping
from typing import Any

from app.guidance import ids as guidance_ids


class BatchStatus(enum.StrEnum):
    PROCESSING = "processing"
    # Every guide can be converted.
    READY = "ready"
    # None can: see the batch's problems.
    FAILED = "failed"


class ProblemCode(enum.StrEnum):
    INVALID_ZIP = "invalid_zip"
    INVALID_MANIFEST = "invalid_manifest"
    INVALID_DETAILS = "invalid_details"
    FILE_MISSING = "file_missing"
    FILE_UNREADABLE = "file_unreadable"
    FILE_NOT_LISTED = "file_not_listed"
    DUPLICATE_GUIDE = "duplicate_guide"
    UNKNOWN_GUIDE = "unknown_guide"
    # The hub cannot convert the document: its staging record says why.
    UNSUPPORTED_DOCUMENT = "unsupported_document"
    UNEXPECTED = "unexpected"


class GuideAction(enum.StrEnum):
    NEW = "new"
    UPDATE = "update"
    # The guide's latest version has the same version number already.
    ALREADY_HELD = "already_held"


@dataclasses.dataclass(frozen=True)
class Problem:
    """Something that stops a batch, with the file and the detail it is about, if it is
    about one."""

    code: ProblemCode
    message: str
    file: str | None = None
    field: str | None = None

    def to_document(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "file": self.file,
            "field": self.field,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Problem:
        return cls(
            code=ProblemCode(document["code"]),
            message=document["message"],
            file=document["file"],
            field=document["field"],
        )


@dataclasses.dataclass(frozen=True)
class ReplacedVersion:
    """The guide a batch's document is a new version of, and its latest version when
    they were matched."""

    document_id: guidance_ids.DocumentId
    version_id: guidance_ids.VersionId
    title: str | None = None
    version_number: str | None = None

    def to_document(self) -> dict[str, Any]:
        return {
            "documentId": self.document_id,
            "versionId": self.version_id,
            "title": self.title,
            "versionNumber": self.version_number,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> ReplacedVersion:
        return cls(
            document_id=document["documentId"],
            version_id=document["versionId"],
            title=document["title"],
            version_number=document["versionNumber"],
        )


@dataclasses.dataclass(frozen=True)
class BatchGuide:
    """One guide of a batch. Each has an upload id of its own, as an upload makes one
    guide only."""

    file: str
    upload_id: guidance_ids.UploadId
    # Minted by the hub: cdp-uploader names only the zip file.
    file_id: guidance_ids.FileId
    version_number: str
    source_link: str
    metadata: Mapping[str, Any]
    # The title the manifest gives: None for the one read from the document.
    title: str | None = None
    # None for a new guide.
    replaces: ReplacedVersion | None = None

    @property
    def action(self) -> GuideAction:
        if self.replaces is None:
            return GuideAction.NEW

        if self.replaces.version_number == self.version_number:
            return GuideAction.ALREADY_HELD

        return GuideAction.UPDATE

    def to_document(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "uploadId": self.upload_id,
            "fileId": self.file_id,
            "versionNumber": self.version_number,
            "sourceLink": self.source_link,
            "metadata": dict(self.metadata),
            "title": self.title,
            "replaces": None if self.replaces is None else self.replaces.to_document(),
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> BatchGuide:
        replaces = document["replaces"]
        return cls(
            file=document["file"],
            upload_id=document["uploadId"],
            file_id=document["fileId"],
            version_number=document["versionNumber"],
            source_link=document["sourceLink"],
            metadata=document["metadata"],
            title=document["title"],
            replaces=(
                None if replaces is None else ReplacedVersion.from_document(replaces)
            ),
        )


@dataclasses.dataclass(frozen=True)
class GuideBatch:
    # The batch's key: the id cdp-uploader gave the zip file.
    file_id: guidance_ids.FileId
    status: BatchStatus
    created_at: dt.datetime
    updated_at: dt.datetime
    expires_at: dt.datetime
    guides: tuple[BatchGuide, ...] = ()
    problems: tuple[Problem, ...] = ()

    def to_document(self) -> dict[str, Any]:
        return {
            "_id": self.file_id,
            "status": self.status.value,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "expiresAt": self.expires_at,
            "guides": [guide.to_document() for guide in self.guides],
            "problems": [problem.to_document() for problem in self.problems],
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> GuideBatch:
        return cls(
            file_id=document["_id"],
            status=BatchStatus(document["status"]),
            created_at=_in_utc(document["createdAt"]),
            updated_at=_in_utc(document["updatedAt"]),
            expires_at=_in_utc(document["expiresAt"]),
            guides=tuple(map(BatchGuide.from_document, document["guides"])),
            problems=tuple(map(Problem.from_document, document["problems"])),
        )


@dataclasses.dataclass(frozen=True)
class BatchSummary:
    """A batch as it is listed: how many guides and problems it has, not what they are."""

    file_id: guidance_ids.FileId
    status: BatchStatus
    created_at: dt.datetime
    updated_at: dt.datetime
    expires_at: dt.datetime
    guide_count: int
    problem_count: int

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> BatchSummary:
        return cls(
            file_id=document["_id"],
            status=BatchStatus(document["status"]),
            created_at=_in_utc(document["createdAt"]),
            updated_at=_in_utc(document["updatedAt"]),
            expires_at=_in_utc(document["expiresAt"]),
            guide_count=document["guideCount"],
            problem_count=document["problemCount"],
        )


def _in_utc(stored: dt.datetime) -> dt.datetime:
    """Mongo gives a time back in UTC without its zone."""
    return stored.replace(tzinfo=stored.tzinfo or dt.UTC)
