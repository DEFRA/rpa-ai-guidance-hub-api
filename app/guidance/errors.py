"""Errors raised while saving a guide."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.guidance import ids


class SaveRefusedError(RuntimeError):
    """Raised when a save is not started."""


class NoSuchGuideError(SaveRefusedError):
    """Raised for a new version of a guide that is not there."""


class NotStagedError(SaveRefusedError):
    """Raised for a file that was never staged, or whose record has expired."""


class NotInUploadError(SaveRefusedError):
    """Raised for a file that is not part of the upload named with it."""


class NotParsedError(SaveRefusedError):
    """Raised for a file whose parse has not completed."""


class NotInBatchError(SaveRefusedError):
    """Raised for a file of a batch that is saved other than from that batch, or for a
    file that is not in the batch it is saved from."""


class ReservedElsewhereError(SaveRefusedError):
    """Raised for a file that is being made into another guide."""


class LinkClaimedError(SaveRefusedError):
    """Raised for a new guide whose source link another upload's save has claimed."""


class ReplacedVersionError(SaveRefusedError):
    """Raised when the version to replace is not the guide's latest any more."""

    def __init__(self, message: str, latest_version_id: ids.VersionId | None) -> None:
        super().__init__(message)

        self.latest_version_id = latest_version_id


class NotStartedError(SaveRefusedError):
    """Raised when the job could not be sent, once that is recorded as a failed save,
    so that nobody follows a save that will never come."""
