from __future__ import annotations

import pytest

from app.common import metrics
from app.guidance.documents.staging import upload_metrics
from app.guidance.parsing import problems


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
    def test_is_counted_by_the_reason_for_the_uploaders_code(
        self, counted, code, reason
    ):
        upload_metrics.rejected(code)

        counted.assert_called_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"Reason": reason}
        )

    @pytest.mark.parametrize(
        "code",
        [None, "", "FILE_VIRUS_1", "file_virus", "not a code"],
        ids=["none", "empty", "unknown code", "lower case", "spaces"],
    )
    def test_with_no_code_or_one_we_do_not_know_is_counted_as_failed(
        self, counted, code
    ):
        """Whatever the uploader sends is never made a dimension value itself."""
        upload_metrics.rejected(code)

        counted.assert_called_once_with(
            upload_metrics.REJECTED_METRIC, 1, {"Reason": "failed"}
        )


class TestProblem:
    @pytest.mark.parametrize(
        ("picture_format", "counted_as"),
        [("emf", "emf"), ("wmf", "wmf"), ("a-format-from-a-file", "other")],
    )
    def test_a_picture_is_counted_by_its_format(
        self, counted, picture_format, counted_as
    ):
        """A format is read from the file, so only known ones become dimensions."""
        found = problems.Problem(
            code=problems.ProblemCode.UNSUPPORTED_PICTURE,
            severity=problems.Severity.ERROR,
            details={"format": picture_format, "count": 4},
        )

        upload_metrics.problem(found, upload_metrics.Stage.CONVERSION)

        counted.assert_called_once_with(
            upload_metrics.PROBLEM_METRIC,
            1,
            {
                "Code": "unsupported_picture",
                "Severity": "error",
                "Stage": "conversion",
                "Format": counted_as,
            },
        )

    def test_a_problem_with_no_format_has_no_format_dimension(self, counted):
        found = problems.Problem(
            code=problems.ProblemCode.UNSUPPORTED_PICTURE,
            severity=problems.Severity.WARNING,
        )

        upload_metrics.problem(found, upload_metrics.Stage.UPLOAD)

        counted.assert_called_once_with(
            upload_metrics.PROBLEM_METRIC,
            1,
            {"Code": "unsupported_picture", "Severity": "warning", "Stage": "upload"},
        )
