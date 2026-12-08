from __future__ import annotations

import pytest

from app.common import metrics
from app.guidance.documents.staging import upload_metrics


@pytest.fixture
def counted(mocker):
    return mocker.patch.object(metrics, "counter")


class TestRejected:
    @pytest.mark.parametrize(
        ("code", "reason"),
        [
            ("FILE_VIRUS", "virus"),
            ("FILE_EMPTY", "invalid"),
            ("FILE_TOO_LARGE", "invalid"),
            ("FILE_INVALID_TYPE", "invalid"),
            ("FILE_UPLOAD_FAILED", "failed"),
            ("FILE_DOWNLOAD_FAILED", "failed"),
        ],
    )
    async def test_is_counted_by_the_reason_for_the_uploaders_code(
        self, counted, code, reason
    ):
        await upload_metrics.rejected(code)

        counted.assert_awaited_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"Reason": reason}
        )

    @pytest.mark.parametrize(
        "code",
        [None, "", "FILE_VIRUS_1", "file_virus", "not a code"],
        ids=["none", "empty", "unknown code", "lower case", "spaces"],
    )
    async def test_with_no_code_or_one_we_do_not_know_is_counted_as_failed(
        self, counted, code
    ):
        """Whatever the uploader sends is never made a dimension value itself."""
        await upload_metrics.rejected(code)

        counted.assert_awaited_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"Reason": "failed"}
        )
