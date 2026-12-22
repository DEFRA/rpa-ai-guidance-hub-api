from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest import mock

import boto3
import botocore.exceptions
import pytest
from moto import mock_aws

from app.common import metrics
from app.guidance.documents.staging import models, service, upload_metrics
from app.guidance.parsing import errors, parser, problems
from app.guidance.parsing import models as parsing_models
from tests.fakes import staging_store as staging_store_fake


@pytest.fixture
def fake_s3() -> Iterator[Any]:
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(
            Bucket="a-bucket",
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )
        client.put_object(Bucket="a-bucket", Key="first.docx", Body=b"first-bytes")
        client.put_object(Bucket="a-bucket", Key="second.docx", Body=b"second-bytes")
        yield client


@pytest.fixture
def staging_service(
    staging_store: staging_store_fake.InMemoryStagingStore, fake_s3: Any
) -> service.StagingService:
    return service.StagingService(staging_store, "a-bucket", fake_s3)


UNSUPPORTED_EMF = problems.Problem(
    code=problems.ProblemCode.UNSUPPORTED_PICTURE,
    severity=problems.Severity.ERROR,
    locations=(problems.Location(section_number="2", section_heading="Applying"),),
    details={"format": "emf", "count": 1},
)


def _refuse_unsupported(_source: bytes) -> parsing_models.MarkdownDocument:
    raise errors.UnsupportedContentError([UNSUPPORTED_EMF])


class TestHandleCallback:
    async def test_claims_unprocessed_document(self, staging_service):
        document = models.UploadedDocument("file-1", "first.docx")

        assert await staging_service.handle_callback(document) is True

    async def test_rejects_already_claimed_document(self, staging_service):
        document = models.UploadedDocument("file-1", "first.docx")

        assert await staging_service.handle_callback(document) is True
        assert await staging_service.handle_callback(document) is False


class TestValidateAndParse:
    async def test_parses_bytes_from_s3_and_marks_complete(
        self,
        staging_service,
        staging_store: staging_store_fake.InMemoryStagingStore,
        monkeypatch: pytest.MonkeyPatch,
    ):
        document = models.UploadedDocument("file-1", "first.docx")
        info = parsing_models.MinimalDocumentInfo(title="Parsed Title", version="1.0")
        monkeypatch.setattr(parser, "parse_docx", lambda _source: None)
        monkeypatch.setattr(parser, "parse_minimal", lambda _source: info)

        await staging_service.handle_callback(document)
        await staging_service.validate_and_parse(document)

        staged_document = await staging_store.get("file-1")
        assert staged_document is not None
        assert staged_document.processing.status == models.ProcessingStatus.COMPLETE
        assert staged_document.title == "Parsed Title"
        assert staged_document.version == "1.0"

    async def test_records_failure_when_document_cannot_be_fully_parsed(
        self,
        staging_service,
        staging_store: staging_store_fake.InMemoryStagingStore,
        monkeypatch: pytest.MonkeyPatch,
    ):
        document = models.UploadedDocument("file-corrupt", "first.docx")
        parse_minimal_calls: list[bytes] = []

        def _raise_parse_error(_source: bytes) -> parsing_models.MarkdownDocument:
            msg = "corrupted zip archive"
            raise errors.DocumentParseError(msg, code=errors.ParseErrorCode.NOT_A_ZIP)

        monkeypatch.setattr(parser, "parse_docx", _raise_parse_error)
        monkeypatch.setattr(
            parser, "parse_minimal", lambda source: parse_minimal_calls.append(source)
        )

        await staging_service.handle_callback(document)
        await staging_service.validate_and_parse(document)

        staged_document = await staging_store.get("file-corrupt")
        assert staged_document is not None
        assert staged_document.processing.status == models.ProcessingStatus.FAILED
        assert staged_document.processing.error == models.ProcessingFailure(
            code=models.ProcessingErrorCode.NOT_A_ZIP, message="corrupted zip archive"
        )
        # Metadata extraction must not run against a document that failed validation.
        assert parse_minimal_calls == []

    async def test_records_every_problem_when_content_cannot_be_shown(
        self,
        staging_service,
        staging_store: staging_store_fake.InMemoryStagingStore,
        monkeypatch: pytest.MonkeyPatch,
    ):
        document = models.UploadedDocument("file-emf", "first.docx")
        monkeypatch.setattr(parser, "parse_docx", _refuse_unsupported)

        await staging_service.handle_callback(document)
        await staging_service.validate_and_parse(document)

        staged_document = await staging_store.get("file-emf")

        assert staged_document is not None
        assert staged_document.processing.status == models.ProcessingStatus.FAILED
        assert staged_document.processing.error.problems == (UNSUPPORTED_EMF,)

        assert (
            staged_document.processing.error.code
            == errors.ParseErrorCode.UNSUPPORTED_CONTENT
        )

        assert "cannot show" in staged_document.processing.error.message


class TestChecksAreCounted:
    @pytest.fixture
    def counted(self, mocker):
        return mocker.patch.object(metrics, "counter")

    @pytest.fixture
    def timed(self, mocker):
        return mocker.patch.object(metrics, "millis")

    async def test_a_document_that_parses_is_counted_and_timed(
        self, staging_service, monkeypatch, counted, timed
    ):
        document = models.UploadedDocument("file-1", "first.docx")
        info = parsing_models.MinimalDocumentInfo(title="Parsed Title")
        monkeypatch.setattr(parser, "parse_docx", lambda _source: None)
        monkeypatch.setattr(parser, "parse_minimal", lambda _source: info)
        await staging_service.handle_callback(document)

        await staging_service.validate_and_parse(document)

        counted.assert_called_once_with(
            upload_metrics.PARSE_METRIC, 1, {"Outcome": "parsed"}
        )
        timed.assert_called_once()
        assert timed.call_args.args[0] == upload_metrics.PARSE_DURATION_METRIC
        assert timed.call_args.args[1] >= 0

    async def test_a_file_that_is_not_a_document_is_counted_and_not_timed(
        self, staging_service, monkeypatch, counted, timed
    ):
        document = models.UploadedDocument("file-1", "first.docx")

        def _raise_parse_error(_source: bytes) -> parsing_models.MarkdownDocument:
            msg = "corrupted zip archive"
            raise errors.DocumentParseError(msg, code=errors.ParseErrorCode.NOT_A_ZIP)

        monkeypatch.setattr(parser, "parse_docx", _raise_parse_error)
        await staging_service.handle_callback(document)

        await staging_service.validate_and_parse(document)

        counted.assert_called_once_with(
            upload_metrics.PARSE_METRIC, 1, {"Outcome": "invalid"}
        )
        timed.assert_not_called()

    async def test_unsupported_content_is_counted_with_each_problem(
        self, staging_service, monkeypatch, counted, timed
    ):
        document = models.UploadedDocument("file-1", "first.docx")
        monkeypatch.setattr(parser, "parse_docx", _refuse_unsupported)

        await staging_service.handle_callback(document)

        await staging_service.validate_and_parse(document)

        assert counted.call_args_list == [
            mock.call(
                upload_metrics.PROBLEM_METRIC,
                1,
                {
                    "Code": "unsupported_picture",
                    "Severity": "error",
                    "Stage": "upload",
                    "Format": "emf",
                },
            ),
            mock.call(upload_metrics.PARSE_METRIC, 1, {"Outcome": "unsupported"}),
        ]
        timed.assert_not_called()

    async def test_a_check_that_itself_fails_is_counted_and_still_raises(
        self, staging_service, staging_store, counted, timed
    ):
        """Nothing marks its record, so it stays in progress: the count is the only
        sign of it besides the log."""
        document = models.UploadedDocument("file-1", "not-in-the-bucket.docx")
        await staging_service.handle_callback(document)

        with pytest.raises(botocore.exceptions.ClientError):
            await staging_service.validate_and_parse(document)

        counted.assert_called_once_with(
            upload_metrics.PARSE_METRIC, 1, {"Outcome": "error"}
        )
        timed.assert_not_called()
        staged = await staging_store.get("file-1")
        assert staged is not None
        assert staged.processing.status == models.ProcessingStatus.IN_PROGRESS


class TestMultiFileUpload:
    async def test_both_files_are_claimed(self, staging_service):
        first = models.UploadedDocument("first-file", "first.docx")
        second = models.UploadedDocument("second-file", "second.docx")

        assert await staging_service.handle_callback(first) is True
        assert await staging_service.handle_callback(second) is True

    async def test_each_file_is_parsed_and_recorded_under_its_own_id(
        self, staging_service, monkeypatch: pytest.MonkeyPatch
    ):
        first = models.UploadedDocument("first-file", "first.docx")
        second = models.UploadedDocument("second-file", "second.docx")

        info_by_bytes = {
            b"first-bytes": parsing_models.MinimalDocumentInfo(title="First"),
            b"second-bytes": parsing_models.MinimalDocumentInfo(title="Second"),
        }
        monkeypatch.setattr(parser, "parse_docx", lambda _source: None)
        monkeypatch.setattr(
            parser, "parse_minimal", lambda source: info_by_bytes[source]
        )

        await staging_service.handle_callback(first)
        await staging_service.handle_callback(second)
        await staging_service.validate_and_parse(first)
        await staging_service.validate_and_parse(second)

        first_status = await staging_service.get_staged_doc("first-file")
        second_status = await staging_service.get_staged_doc("second-file")

        assert first_status is not None
        assert first_status.title == "First"
        assert first_status.processing.status == models.ProcessingStatus.COMPLETE
        assert second_status is not None
        assert second_status.title == "Second"
        assert second_status.processing.status == models.ProcessingStatus.COMPLETE

    async def test_one_file_failing_to_validate_does_not_affect_the_other(
        self, staging_service, monkeypatch: pytest.MonkeyPatch
    ):
        first = models.UploadedDocument("first-file", "first.docx")
        second = models.UploadedDocument("second-file", "second.docx")

        def _parse_docx(source: bytes) -> parsing_models.MarkdownDocument | None:
            if source == b"first-bytes":
                reason = "not a Word document"
                raise errors.DocumentParseError(
                    reason, code=errors.ParseErrorCode.NOT_A_ZIP
                )
            return None

        monkeypatch.setattr(parser, "parse_docx", _parse_docx)
        monkeypatch.setattr(
            parser,
            "parse_minimal",
            lambda _source: parsing_models.MinimalDocumentInfo(title="Second"),
        )

        await staging_service.handle_callback(first)
        await staging_service.handle_callback(second)
        await staging_service.validate_and_parse(first)
        await staging_service.validate_and_parse(second)

        first_status = await staging_service.get_staged_doc("first-file")
        second_status = await staging_service.get_staged_doc("second-file")

        assert first_status is not None
        assert first_status.processing.status == models.ProcessingStatus.FAILED
        assert second_status is not None
        assert second_status.processing.status == models.ProcessingStatus.COMPLETE


class TestGetStagedDoc:
    async def test_returns_document_from_store(self, staging_service):
        first = models.UploadedDocument("first-file", "first.docx")
        await staging_service.handle_callback(first)

        staged_document = await staging_service.get_staged_doc("first-file")

        assert staged_document is not None
        assert staged_document.file_id == "first-file"

    async def test_returns_none_when_store_has_no_document(self, staging_service):
        staged_document = await staging_service.get_staged_doc("missing-id")

        assert staged_document is None
