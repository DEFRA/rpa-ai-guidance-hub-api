from __future__ import annotations

import pytest

from app.common import metrics
from app.guidance.documents.staging import upload_metrics


@pytest.fixture
def counted(mocker):
    return mocker.patch.object(metrics, "counter")


class TestRejected:
    @pytest.mark.parametrize("code", ["FILE_VIRUS", "FILE_INVALID_TYPE"])
    async def test_is_counted_by_the_uploaders_code(self, counted, code):
        await upload_metrics.rejected(code)

        counted.assert_awaited_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"ErrorCode": code}
        )

    async def test_with_no_code_is_counted_as_unknown(self, counted):
        await upload_metrics.rejected(None)

        counted.assert_awaited_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"ErrorCode": "UNKNOWN"}
        )

    @pytest.mark.parametrize(
        "code",
        ["not a code", "file_virus", "", "X" * 41, "FILE-VIRUS"],
        ids=["spaces", "lower case", "empty", "long", "hyphen"],
    )
    async def test_with_a_code_of_an_unexpected_shape_is_counted_as_other(
        self, counted, code
    ):
        """Whatever the uploader sends is not made a dimension value as it stands."""
        await upload_metrics.rejected(code)

        counted.assert_awaited_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"ErrorCode": "OTHER"}
        )
