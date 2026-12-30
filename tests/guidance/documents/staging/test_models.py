import uuid
from datetime import UTC, datetime

import pytest

from app.guidance.documents.staging import models
from app.guidance.parsing import problems

UNSUPPORTED_EMF = problems.Problem(
    code=problems.ProblemCode.UNSUPPORTED_PICTURE,
    severity=problems.Severity.ERROR,
    locations=(
        problems.Location(
            section_number="2.1", section_heading="Checking a claim", count=2
        ),
        problems.Location(section_number="A", section_heading="Annex A forms"),
    ),
    details={"format": "emf", "count": 3},
)

BATCH = uuid.UUID("0199b8a2-4c1e-7b3a-9d2f-6a1e3c5b7d90")


class TestStagedDocument:
    def test_round_trip_document_serialization(self):
        created_at = datetime(2026, 9, 10, 12, 0, 0, tzinfo=UTC)
        updated_at = datetime(2026, 9, 10, 12, 5, 0, tzinfo=UTC)
        last_modified = datetime(2026, 3, 4, 10, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="staged-123",
            processing=models.Processing(
                stage=models.ProcessingStage.PARSE,
                status=models.ProcessingStatus.COMPLETE,
            ),
            path="scanned/staged.docx",
            created_at=created_at,
            updated_at=updated_at,
            title="Guidance Title",
            version="1.0.0",
            last_modified=last_modified,
            document_id_link="https://example.sharepoint.com/_layouts/15/DocIdRedir.aspx?ID=A-1",
            batch_id=BATCH,
        )

        doc = staged_document.to_document()

        assert doc == {
            "_id": "staged-123",
            "processing": {
                "stage": "parse",
                "status": "complete",
                "steps": None,
                "error": None,
            },
            "path": "scanned/staged.docx",
            "created_at": created_at,
            "updated_at": updated_at,
            "title": "Guidance Title",
            "version": "1.0.0",
            "last_modified": last_modified,
            "document_id_link": (
                "https://example.sharepoint.com/_layouts/15/DocIdRedir.aspx?ID=A-1"
            ),
            "document_id": None,
            "version_id": None,
            "promoted_at": None,
            "batch_id": BATCH,
        }

        reconstituted = models.StagedDocument.from_document(doc)
        assert reconstituted == staged_document

    def test_from_document_handles_missing_optional_fields_as_none(self):
        created_at = datetime(2026, 9, 10, 12, 0, 0, tzinfo=UTC)
        updated_at = datetime(2026, 9, 10, 12, 5, 0, tzinfo=UTC)
        doc = {
            "_id": "staged-bare",
            "processing": {"stage": "parse", "status": "in_progress"},
            "path": "scanned/bare.docx",
            "created_at": created_at,
            "updated_at": updated_at,
        }

        staged_document = models.StagedDocument.from_document(doc)

        assert staged_document.file_id == "staged-bare"
        assert staged_document.processing.status == models.ProcessingStatus.IN_PROGRESS
        assert staged_document.title is None
        assert staged_document.version is None
        assert staged_document.last_modified is None
        assert staged_document.processing.error is None

    def test_an_error_reads_back_as_it_was_stored(self):
        created_at = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="staged-codes",
            processing=models.Processing(
                stage=models.ProcessingStage.PARSE,
                status=models.ProcessingStatus.FAILED,
                error=models.ProcessingFailure(
                    code=models.ProcessingErrorCode.NOT_A_WORD_DOCUMENT,
                    message="Source is not a Word document.",
                ),
            ),
            path="upload/staged-codes",
            created_at=created_at,
            updated_at=created_at,
        )

        doc = staged_document.to_document()

        assert doc["processing"]["error"] == {
            "code": "not_a_word_document",
            "message": "Source is not a Word document.",
            "problems": [],
        }
        assert models.StagedDocument.from_document(doc) == staged_document

    def test_problems_read_back_as_they_were_stored(self):
        created_at = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="staged-emf",
            processing=models.Processing(
                stage=models.ProcessingStage.PARSE,
                status=models.ProcessingStatus.FAILED,
                error=models.ProcessingFailure(
                    code=models.ProcessingErrorCode.UNSUPPORTED_CONTENT,
                    message="The guide has pictures in a format the hub cannot show.",
                    problems=(UNSUPPORTED_EMF,),
                ),
            ),
            path="upload/staged-emf",
            created_at=created_at,
            updated_at=created_at,
        )

        doc = staged_document.to_document()

        assert doc["processing"]["error"]["problems"] == [
            {
                "code": "unsupported_picture",
                "severity": "error",
                "locations": [
                    {
                        "section_number": "2.1",
                        "section_heading": "Checking a claim",
                        "excerpt": None,
                        "count": 2,
                    },
                    {
                        "section_number": "A",
                        "section_heading": "Annex A forms",
                        "excerpt": None,
                        "count": 1,
                    },
                ],
                "details": {"format": "emf", "count": 3},
            }
        ]
        assert models.StagedDocument.from_document(doc) == staged_document

    def test_how_far_saving_has_got_reads_back_as_it_was_stored(self):
        created_at = datetime(2026, 10, 7, 12, 0, 0, tzinfo=UTC)
        staged_document = models.StagedDocument(
            file_id="staged-saving",
            processing=models.Processing(
                stage=models.ProcessingStage.SAVE,
                status=models.ProcessingStatus.IN_PROGRESS,
                steps=models.ProcessingSteps(completed=12, total=74),
            ),
            path="upload/staged-saving",
            created_at=created_at,
            updated_at=created_at,
        )

        doc = staged_document.to_document()

        assert doc["processing"] == {
            "stage": "save",
            "status": "in_progress",
            "steps": {"completed": 12, "total": 74},
            "error": None,
        }
        assert models.StagedDocument.from_document(doc) == staged_document


class TestProcessing:
    @pytest.mark.parametrize(
        ("stage", "status", "parsed"),
        [
            ("parse", "pending", False),
            ("parse", "in_progress", False),
            ("parse", "failed", False),
            ("parse", "complete", True),
            ("save", "in_progress", True),
            ("save", "failed", True),
            ("save", "complete", True),
        ],
    )
    def test_is_parsed_from_the_end_of_its_parse_on(self, stage, status, parsed):
        processing = models.Processing(
            stage=models.ProcessingStage(stage), status=models.ProcessingStatus(status)
        )

        assert processing.is_parsed is parsed


class TestARecordWrittenBeforeProcessingWasKept:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            (
                {"parsing_status": "in_progress"},
                models.Processing(
                    models.ProcessingStage.PARSE, models.ProcessingStatus.IN_PROGRESS
                ),
            ),
            (
                {"parsing_status": "failed", "parse_error": "not a .docx"},
                models.Processing(
                    models.ProcessingStage.PARSE,
                    models.ProcessingStatus.FAILED,
                    error=models.ProcessingFailure(
                        models.ProcessingErrorCode.UNEXPECTED, "not a .docx"
                    ),
                ),
            ),
            (
                {
                    "parsing_status": "complete",
                    "saving_status": "in_progress",
                    "save_steps_completed": 12,
                    "save_steps_total": 74,
                    "save_error": None,
                },
                models.Processing(
                    models.ProcessingStage.SAVE,
                    models.ProcessingStatus.IN_PROGRESS,
                    steps=models.ProcessingSteps(completed=12, total=74),
                ),
            ),
            (
                {
                    "parsing_status": "complete",
                    "saving_status": "failed",
                    "save_steps_completed": 0,
                    "save_steps_total": None,
                    "save_error": "refused",
                },
                models.Processing(
                    models.ProcessingStage.SAVE,
                    models.ProcessingStatus.FAILED,
                    steps=models.ProcessingSteps(completed=0),
                    error=models.ProcessingFailure(
                        models.ProcessingErrorCode.UNEXPECTED, "refused"
                    ),
                ),
            ),
        ],
        ids=["parsing", "parse failed", "saving", "save failed"],
    )
    def test_reads_as_the_stage_it_is_at(self, fields, expected):
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        document = {
            "_id": "staged-legacy",
            "path": "upload/staged-legacy",
            "created_at": now,
            "updated_at": now,
            **fields,
        }

        staged = models.StagedDocument.from_document(document)

        assert staged.processing == expected
