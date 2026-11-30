"""Metrics for an upload's first steps: cdp-uploader's callback, and the check that
what it delivered is a Word document.

Dimensions have a few fixed values each: never a file, upload or user id.
"""

from __future__ import annotations

import enum
import re

from app.common import metrics

# Each file in a callback, by `Result` (see `Callback`).
CALLBACK_METRIC = "UploadCallback"
# A file cdp-uploader refused, by its `ErrorCode`.
REJECTED_METRIC = "UploadRejected"
# Each check, by `Outcome` (see `Parse`).
PARSE_METRIC = "UploadParse"
# How long a check took, of those that found a document.
PARSE_DURATION_METRIC = "UploadParseDuration"

# What cdp-uploader's codes look like (FILE_VIRUS, FILE_INVALID_TYPE...). Anything
# else is not made a dimension value.
_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,39}$")


class Callback(enum.StrEnum):
    # The file was claimed, and its check started.
    ACCEPTED = "accepted"
    # Already claimed by an earlier callback.
    DUPLICATE = "duplicate"
    # A callback that names no completed file.
    EMPTY = "empty"


class Parse(enum.StrEnum):
    PARSED = "parsed"
    # Not a Word document.
    INVALID = "invalid"
    # The check itself failed (S3 or MongoDB, say), so the upload is left unchecked.
    ERROR = "error"


async def callback(result: Callback) -> None:
    await metrics.counter(CALLBACK_METRIC, 1, {"Result": result.value})


async def rejected(error_code: str | None) -> None:
    if error_code is None:
        code = "UNKNOWN"
    else:
        code = error_code if _ERROR_CODE.fullmatch(error_code) else "OTHER"
    await metrics.counter(REJECTED_METRIC, 1, {"ErrorCode": code})


async def parsed(outcome: Parse) -> None:
    await metrics.counter(PARSE_METRIC, 1, {"Outcome": outcome.value})


async def parse_duration(milliseconds: float) -> None:
    await metrics.millis(PARSE_DURATION_METRIC, milliseconds)
