"""Metrics for an upload's first steps: cdp-uploader's callback, and the check that
what it delivered is a Word document.

Dimensions have a few fixed values each: never a file, upload or user id.
"""

from __future__ import annotations

import enum

from app.common import metrics
from app.guidance.parsing import problems as parse_problems

# Each file in a callback, by `Result` (see `Callback`).
CALLBACK_METRIC = "UploadCallback"
# A file cdp-uploader refused, by `Reason` (see `Rejection`).
REJECTED_METRIC = "UploadRejected"
# Each check, by `Outcome` (see `Parse`).
PARSE_METRIC = "UploadParse"
# How long a check took, of those that found a document.
PARSE_DURATION_METRIC = "UploadParseDuration"
# Counted at conversion too, where it means the upload's check missed the problem.
PROBLEM_METRIC = "ParseProblem"


class Callback(enum.StrEnum):
    # The file was claimed, and its check started.
    ACCEPTED = "accepted"
    # Already claimed by an earlier callback.
    DUPLICATE = "duplicate"
    # A callback that names no completed file.
    EMPTY = "empty"


class Rejection(enum.StrEnum):
    VIRUS = "virus"
    # Something the user can fix: an empty file, one too large or of the wrong type.
    INVALID = "invalid"
    # cdp-uploader could not take the file, or gave a code we do not know.
    FAILED = "failed"


# cdp-uploader's error codes, from its README. Any other code, or none, is FAILED.
_REJECTIONS = {
    "FILE_VIRUS": Rejection.VIRUS,
    "FILE_EMPTY": Rejection.INVALID,
    "FILE_TOO_LARGE": Rejection.INVALID,
    "FILE_INVALID_TYPE": Rejection.INVALID,
}


class Parse(enum.StrEnum):
    PARSED = "parsed"
    # Not a Word document.
    INVALID = "invalid"
    UNSUPPORTED = "unsupported"
    # The check itself failed (S3 or MongoDB, say), so the upload is left unchecked.
    ERROR = "error"


class Stage(enum.StrEnum):
    UPLOAD = "upload"
    CONVERSION = "conversion"


# The formats worth telling apart. The rest are "other", as the name comes from the file.
_PICTURE_FORMATS = frozenset({"emf", "wmf", "gif", "bmp", "tiff", "svg"})


def callback(result: Callback) -> None:
    metrics.counter(CALLBACK_METRIC, 1, {"Result": result.value})


def rejected(error_code: str | None) -> None:
    reason = _REJECTIONS.get(error_code or "", Rejection.FAILED)

    metrics.counter(REJECTED_METRIC, 1, {"Reason": reason.value})


def parsed(outcome: Parse) -> None:
    metrics.counter(PARSE_METRIC, 1, {"Outcome": outcome.value})


def parse_duration(milliseconds: float) -> None:
    metrics.millis(PARSE_DURATION_METRIC, milliseconds)


def problem(found: parse_problems.Problem, stage: Stage) -> None:
    dimensions = {
        "Code": found.code.value,
        "Severity": found.severity.value,
        "Stage": stage.value,
    }

    if "format" in found.details:
        picture_format = str(found.details["format"])
        dimensions["Format"] = (
            picture_format if picture_format in _PICTURE_FORMATS else "other"
        )

    metrics.counter(PROBLEM_METRIC, 1, dimensions)
