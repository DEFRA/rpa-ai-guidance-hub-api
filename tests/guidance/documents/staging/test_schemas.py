from datetime import UTC, datetime

import pydantic
import pytest

import app.entrypoints.fastapi
from app.guidance.documents.staging import models, schemas
from app.guidance.parsing import errors, problems
from tests.fixtures import cdp_uploader


class TestUploadedDocument:
    def test_projects_the_completed_file(self):
        payload = schemas.UploadCallbackPayload.model_validate(
            cdp_uploader.cdp_callback_payload()
        )

        documents = payload.uploaded_documents()

        assert documents == [
            models.UploadedDocument(
                file_id="9fcaabe5-77ec-44db-8356-3a6e8dc51b13",
                s3_key="scanned/3b0b2a02-a669-44ba-9b78-bd5cb8460253/9fcaabe5-77ec-44db-8356-3a6e8dc51b13",
            )
        ]

    def test_ignores_non_file_form_fields(self):
        """`form.button` has no `fileId` and must not be mistaken for a file."""
        payload = schemas.UploadCallbackPayload.model_validate(
            cdp_uploader.cdp_callback_payload(
                extra_form_fields={"submit_button": "submit"}
            )
        )

        documents = payload.uploaded_documents()

        assert len(documents) == 1
        assert documents[0].file_id == "9fcaabe5-77ec-44db-8356-3a6e8dc51b13"

    def test_returns_empty_when_no_file_has_completed(self):
        body = cdp_uploader.cdp_callback_payload(
            cdp_uploader.uploaded_file_entry(file_status="pending")
        )
        payload = schemas.UploadCallbackPayload.model_validate(body)

        assert payload.uploaded_documents() == []

    @pytest.mark.parametrize("error_code", ["FILE_VIRUS", "FILE_INVALID_TYPE"])
    def test_skips_rejected_files_that_have_no_s3_key(self, error_code):
        body = cdp_uploader.cdp_callback_payload(
            cdp_uploader.rejected_file_entry(error_code=error_code),
            number_of_rejected_files=1,
        )
        payload = schemas.UploadCallbackPayload.model_validate(body)

        assert payload.uploaded_documents() == []

    def test_skips_an_entry_with_a_file_id_but_no_file_status(self):
        body = cdp_uploader.cdp_callback_payload(
            {"fileId": "9fcaabe5-77ec-44db-8356-3a6e8dc51b13"}
        )
        payload = schemas.UploadCallbackPayload.model_validate(body)

        assert payload.uploaded_documents() == []

    def test_projects_only_the_completed_file_among_rejected_ones(self):
        payload = schemas.UploadCallbackPayload.model_validate(
            cdp_uploader.cdp_callback_payload(
                [
                    cdp_uploader.rejected_file_entry(file_id="bad"),
                    cdp_uploader.uploaded_file_entry(file_id="good"),
                ],
                number_of_rejected_files=1,
            )
        )

        assert [d.file_id for d in payload.uploaded_documents()] == ["good"]

    def test_rejects_a_completed_file_without_an_s3_key(self):
        entry = cdp_uploader.uploaded_file_entry()
        del entry["s3Key"]

        body = cdp_uploader.cdp_callback_payload(entry)

        with pytest.raises(pydantic.ValidationError):
            schemas.UploadCallbackPayload.model_validate(body)

    def test_returns_empty_with_no_file_field_at_all(self):
        payload = schemas.UploadCallbackPayload.model_validate(
            {"uploadStatus": "ready", "form": {"button": "upload"}}
        )

        assert payload.uploaded_documents() == []

    def test_projects_every_completed_file_from_a_multi_file_field(self):
        """AC: multiple files are possible - a field's value can be a list, and
        each completed file gets its own document, keyed by its own file_id."""
        first = cdp_uploader.uploaded_file_entry(file_id="first")
        second = cdp_uploader.uploaded_file_entry(file_id="second")
        payload = schemas.UploadCallbackPayload.model_validate(
            cdp_uploader.cdp_callback_payload([first, second])
        )

        documents = payload.uploaded_documents()

        assert [document.file_id for document in documents] == ["first", "second"]

    def test_ignores_extra_fields_on_the_payload(self):
        """A future cdp-uploader field is not this endpoint's problem."""
        schemas.UploadCallbackPayload.model_validate(
            cdp_uploader.cdp_callback_payload(extra_attribute=123)
        )


class TestStagedDocumentResponse:
    def test_from_staged_document_maps_all_fields(self):
        created_at = datetime(2026, 9, 10, 12, 0, 0, tzinfo=UTC)
        updated_at = datetime(2026, 9, 10, 12, 5, 0, tzinfo=UTC)
        last_modified = datetime(2026, 3, 4, 10, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="f-456",
            parsing_status=models.ParsingStatus.COMPLETE,
            path="scanned/f-456.docx",
            created_at=created_at,
            updated_at=updated_at,
            title="Guidance Scheme B",
            version="2.0",
            last_modified=last_modified,
            parse_error=None,
        )

        response = schemas.StagedDocumentResponse.from_staged_document(staged_document)

        assert response.file_id == "f-456"
        assert response.parsing_status == models.ParsingStatus.COMPLETE
        assert response.title == "Guidance Scheme B"
        assert response.version == "2.0"
        assert response.last_modified == last_modified
        assert response.parsing_error is None

    def test_serializes_with_camel_case_aliases(self):
        created_at = datetime(2026, 9, 10, 12, 0, 0, tzinfo=UTC)
        updated_at = datetime(2026, 9, 10, 12, 5, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="f-789",
            parsing_status=models.ParsingStatus.FAILED,
            path="scanned/f-789.docx",
            created_at=created_at,
            updated_at=updated_at,
            parse_error="Invalid docx",
        )

        response = schemas.StagedDocumentResponse.from_staged_document(staged_document)
        dumped = response.model_dump(by_alias=True)

        assert dumped["fileId"] == "f-789"
        assert dumped["parsingStatus"] == "failed"
        assert dumped["parsingError"] == "Invalid docx"
        assert "file_id" not in dumped

    def test_says_what_the_parse_found_wrong_and_where(self):
        created_at = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        found = problems.Problem(
            code=problems.ProblemCode.UNSUPPORTED_PICTURE,
            severity=problems.Severity.ERROR,
            locations=(
                problems.Location(section_number="2.1", section_heading="Applying"),
            ),
            details={"format": "emf", "count": 2},
        )
        staged_document = models.StagedDocument(
            file_id="f-emf",
            parsing_status=models.ParsingStatus.FAILED,
            path="upload/f-emf",
            created_at=created_at,
            updated_at=created_at,
            parse_error="The guide has pictures in a format the hub cannot show.",
            parse_problems=(found,),
        )

        dumped = schemas.StagedDocumentResponse.from_staged_document(
            staged_document
        ).model_dump(by_alias=True, mode="json")

        assert dumped["parsingProblems"] == [
            {
                "code": "unsupported_picture",
                "severity": "error",
                "locations": [
                    {
                        "sectionNumber": "2.1",
                        "sectionHeading": "Applying",
                        "excerpt": None,
                    }
                ],
                "details": {"format": "emf", "count": 2},
            }
        ]
        assert dumped["saveProblems"] == []

    def test_says_why_each_stage_failed_as_a_code(self):
        created_at = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="f-codes",
            parsing_status=models.ParsingStatus.FAILED,
            path="upload/f-codes",
            created_at=created_at,
            updated_at=created_at,
            parse_error="Source is not a .docx file: it is not a zip archive.",
            parse_error_code=errors.ParseErrorCode.NOT_A_ZIP,
            save_error="nothing there",
            save_error_code=models.SaveErrorCode.SOURCE_MISSING,
        )

        dumped = schemas.StagedDocumentResponse.from_staged_document(
            staged_document
        ).model_dump(by_alias=True, mode="json")

        assert dumped["parsingErrorCode"] == "not_a_zip"
        assert dumped["saveErrorCode"] == "source_missing"

    def test_has_no_codes_for_stages_that_did_not_fail(self):
        created_at = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="f-fine",
            parsing_status=models.ParsingStatus.COMPLETE,
            path="upload/f-fine",
            created_at=created_at,
            updated_at=created_at,
        )

        dumped = schemas.StagedDocumentResponse.from_staged_document(
            staged_document
        ).model_dump(by_alias=True, mode="json")

        assert dumped["parsingErrorCode"] is None
        assert dumped["saveErrorCode"] is None

    def test_says_how_far_saving_has_got(self):
        created_at = datetime(2026, 10, 7, 12, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="f-saving",
            parsing_status=models.ParsingStatus.COMPLETE,
            path="upload/f-saving",
            created_at=created_at,
            updated_at=created_at,
            saving_status=models.SavingStatus.FAILED,
            save_steps_completed=3,
            save_steps_total=74,
            save_error="The document store refused a write",
        )

        dumped = schemas.StagedDocumentResponse.from_staged_document(
            staged_document
        ).model_dump(by_alias=True, mode="json")

        assert dumped["savingStatus"] == "failed"
        assert dumped["saveStepsCompleted"] == 3
        assert dumped["saveStepsTotal"] == 74
        assert dumped["saveError"] == "The document store refused a write"


class TestOpenApi:
    @pytest.mark.parametrize(
        ("name", "codes"),
        [
            ("ParseErrorCode", errors.ParseErrorCode),
            ("SaveErrorCode", models.SaveErrorCode),
        ],
    )
    def test_lists_every_code(self, name, codes):
        schema = app.entrypoints.fastapi.openapi_schema(auth=True)

        assert schema["components"]["schemas"][name]["enum"] == [
            code.value for code in codes
        ]
