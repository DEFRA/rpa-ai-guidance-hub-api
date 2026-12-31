"""Integration tests for `MongoStagingStore` using testcontainers MongoDB.

Exercises real MongoDB operations: TTL index creation, upsert & duplicate key handling
during claim, update mutations, and round-trip retrieval.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.guidance import errors as guidance_errors
from app.guidance.documents.staging import models, store
from app.guidance.parsing import errors, problems
from app.guidance.parsing import models as parsing_models

UNSUPPORTED_WMF = problems.Problem(
    code=problems.ProblemCode.UNSUPPORTED_PICTURE,
    severity=problems.Severity.ERROR,
    locations=(
        problems.Location(section_number="1", section_heading="Applying"),
        problems.Location(section_number="3.2", section_heading="Paying"),
    ),
    details={"format": "wmf", "count": 2},
)

RETENTION_SECONDS = 14400

REFUSED_WRITE = "The document store refused a write"
UNEXPECTED = models.ProcessingErrorCode.UNEXPECTED
UNSUPPORTED = models.ProcessingErrorCode.UNSUPPORTED_CONTENT


@pytest.fixture
def staging_store(mongo_database) -> store.MongoStagingStore:
    return store.MongoStagingStore(mongo_database, RETENTION_SECONDS)


class TestEnsureIndexes:
    async def test_creates_ttl_index_on_expires_at(self, staging_store, mongo_database):
        await staging_store.ensure_indexes()

        index_info = await mongo_database[store.COLLECTION_NAME].index_information()

        assert "expires_at_1" in index_info
        assert index_info["expires_at_1"]["expireAfterSeconds"] == 0
        assert index_info["expires_at_1"]["key"] == [("expires_at", 1)]


class TestClaim:
    async def test_inserts_pending_document_and_sets_in_progress_with_retention_ttl(
        self, staging_store, mongo_database
    ):
        file_id = "test-file-1"
        s3_path = "scanned/test-file-1.docx"
        before = datetime.now(UTC) - timedelta(seconds=1)

        claimed = await staging_store.claim(file_id, s3_path)

        assert claimed is True
        raw_doc = await mongo_database[store.COLLECTION_NAME].find_one({"_id": file_id})
        assert raw_doc is not None
        assert raw_doc["_id"] == file_id
        assert raw_doc["path"] == s3_path
        assert (
            raw_doc["processing"]["status"] == models.ProcessingStatus.IN_PROGRESS.value
        )
        created_at = raw_doc["created_at"].replace(tzinfo=UTC)
        updated_at = raw_doc["updated_at"].replace(tzinfo=UTC)
        assert created_at >= before
        assert updated_at >= before
        # Retention TTL matches roughly now + 14400s
        expected_expiry = raw_doc["updated_at"] + timedelta(seconds=RETENTION_SECONDS)
        assert abs((raw_doc["expires_at"] - expected_expiry).total_seconds()) < 2

    async def test_returns_false_when_document_has_already_been_claimed(
        self, staging_store
    ):
        file_id = "test-file-duplicate"
        s3_path = "scanned/test-file.docx"

        first_claim = await staging_store.claim(file_id, s3_path)
        second_claim = await staging_store.claim(file_id, s3_path)

        assert first_claim is True
        assert second_claim is False


class TestMarkComplete:
    async def test_updates_status_and_metadata_in_mongo(self, staging_store):
        file_id = "test-file-complete"

        await staging_store.claim(file_id, "scanned/complete.docx")

        last_modified = datetime(2026, 3, 4, 10, 0, tzinfo=UTC)
        info = parsing_models.MinimalDocumentInfo(
            title="Guidance Scheme A",
            version="1.2",
            last_modified=last_modified,
            document_id_link="https://example.sharepoint.com/_layouts/15/DocIdRedir.aspx?ID=A-1-2",
        )

        await staging_store.mark_complete(file_id, info)

        staged_document = await staging_store.get(file_id)

        assert staged_document is not None
        assert staged_document.processing.status == models.ProcessingStatus.COMPLETE
        assert staged_document.title == "Guidance Scheme A"
        assert staged_document.version == "1.2"
        assert staged_document.last_modified == last_modified
        assert staged_document.document_id_link == (
            "https://example.sharepoint.com/_layouts/15/DocIdRedir.aspx?ID=A-1-2"
        )
        assert staged_document.processing.error is None


class TestMarkFailed:
    async def test_updates_status_and_error_reason_in_mongo(self, staging_store):
        file_id = "test-file-failed"

        await staging_store.claim(file_id, "scanned/corrupted.docx")

        await staging_store.mark_failed(
            file_id, "Corrupted archive header", errors.ParseErrorCode.NOT_A_ZIP
        )

        staged_document = await staging_store.get(file_id)

        assert staged_document is not None
        assert staged_document.processing.status == models.ProcessingStatus.FAILED
        assert staged_document.processing.error == models.ProcessingFailure(
            code=models.ProcessingErrorCode.NOT_A_ZIP,
            message="Corrupted archive header",
        )

    async def test_keeps_every_problem_found(self, staging_store):
        file_id = f"test-file-problems-{uuid.uuid4()}"
        await staging_store.claim(file_id, "scanned/pictures.docx")

        await staging_store.mark_failed(
            file_id,
            "The guide has pictures...",
            errors.ParseErrorCode.UNSUPPORTED_CONTENT,
            (UNSUPPORTED_WMF,),
        )

        staged_document = await staging_store.get(file_id)

        assert staged_document is not None
        assert staged_document.processing.error.problems == (UNSUPPORTED_WMF,)


class TestGet:
    async def test_reconstitutes_staged_document_when_found(self, staging_store):
        file_id = "test-file-get"
        await staging_store.claim(file_id, "scanned/get.docx")

        staged_document = await staging_store.get(file_id)

        assert staged_document is not None
        assert staged_document.file_id == file_id
        assert staged_document.path == "scanned/get.docx"
        assert staged_document.processing.status == models.ProcessingStatus.IN_PROGRESS

    async def test_returns_none_when_not_found(self, staging_store):
        staged_document = await staging_store.get("non-existent-id")

        assert staged_document is None


class TestReserveIds:
    """The ids a document made from a file is stored under: minted once, on the
    file's staging record, and the same for every attempt after."""

    async def _parsed(self, staging_store, file_id: str) -> None:
        await staging_store.claim(file_id, f"upload/{file_id}")
        await staging_store.mark_complete(
            file_id,
            parsing_models.MinimalDocumentInfo(
                title="Claims", version="1", last_modified=None
            ),
        )

    async def test_reserves_a_pair_of_uuids_on_a_parsed_file(
        self, staging_store, mongo_database
    ):
        file_id = f"reserve-{uuid.uuid4()}"
        await self._parsed(staging_store, file_id)

        staged = await staging_store.reserve_ids(file_id)

        assert staged is not None
        assert staged.document_id != staged.version_id
        raw = await mongo_database[store.COLLECTION_NAME].find_one({"_id": file_id})
        assert (raw["document_id"], raw["version_id"]) == (
            staged.document_id,
            staged.version_id,
        )

    async def test_the_reserved_ids_are_stored_as_native_time_ordered_uuids(
        self, staging_store, mongo_database
    ):
        file_id = f"reserve-{uuid.uuid4()}"
        await self._parsed(staging_store, file_id)

        await staging_store.reserve_ids(file_id)

        raw = await mongo_database[store.COLLECTION_NAME].find_one({"_id": file_id})
        assert isinstance(raw["document_id"], uuid.UUID)
        assert isinstance(raw["version_id"], uuid.UUID)
        assert (raw["document_id"].version, raw["version_id"].version) == (7, 7)

    async def test_for_a_new_version_reserves_its_documents_id(self, staging_store):
        """A new version of a document there already is stored under that document."""
        file_id = f"reserve-{uuid.uuid4()}"
        await self._parsed(staging_store, file_id)
        document = uuid.uuid7()

        staged = await staging_store.reserve_ids(file_id, document)

        assert staged.document_id == document

    async def test_reserved_for_one_document_it_stays_reserved_for_it(
        self, staging_store
    ):
        file_id = f"reserve-{uuid.uuid4()}"
        await self._parsed(staging_store, file_id)
        first = await staging_store.reserve_ids(file_id)

        again = await staging_store.reserve_ids(file_id, uuid.uuid7())

        assert again.document_id == first.document_id

    async def test_reserving_again_gives_the_same_ids(self, staging_store):
        file_id = f"reserve-{uuid.uuid4()}"
        await self._parsed(staging_store, file_id)

        first = await staging_store.reserve_ids(file_id)
        second = await staging_store.reserve_ids(file_id)

        assert first is not None
        assert second is not None
        assert (second.document_id, second.version_id) == (
            first.document_id,
            first.version_id,
        )

    async def test_requests_racing_to_reserve_all_get_the_same_ids(self, staging_store):
        """A double submission: whichever lands first decides, and the rest read
        its ids rather than minting their own."""
        file_id = f"reserve-{uuid.uuid4()}"
        await self._parsed(staging_store, file_id)

        reserved = await asyncio.gather(
            *(staging_store.reserve_ids(file_id) for _ in range(10))
        )

        assert len({(s.document_id, s.version_id) for s in reserved}) == 1

    async def test_reserves_nothing_for_a_file_that_is_not_staged(self, staging_store):
        assert await staging_store.reserve_ids(f"never-{uuid.uuid4()}") is None

    @pytest.mark.parametrize("failed", [False, True])
    async def test_reserves_nothing_for_a_file_whose_parse_is_not_complete(
        self, staging_store, mongo_database, failed
    ):
        file_id = f"reserve-{uuid.uuid4()}"
        await staging_store.claim(file_id, f"upload/{file_id}")
        if failed:
            await staging_store.mark_failed(
                file_id, "not a .docx", errors.ParseErrorCode.NOT_A_WORD_DOCUMENT
            )

        assert await staging_store.reserve_ids(file_id) is None
        raw = await mongo_database[store.COLLECTION_NAME].find_one({"_id": file_id})
        assert "document_id" not in raw


class TestPromote:
    async def test_marks_the_file_as_promoted_and_keeps_its_record(self, staging_store):
        file_id = f"promote-{uuid.uuid4()}"
        await TestReserveIds()._parsed(staging_store, file_id)
        reserved = await staging_store.reserve_ids(file_id)
        before = datetime.now(UTC) - timedelta(seconds=1)

        await staging_store.promote(file_id)

        staged = await staging_store.get(file_id)
        assert staged is not None
        assert staged.promoted_at is not None
        assert staged.promoted_at >= before
        assert staged.document_id == reserved.document_id

    async def test_a_file_not_yet_promoted_has_no_promotion(self, staging_store):
        file_id = f"promote-{uuid.uuid4()}"
        await staging_store.claim(file_id, f"upload/{file_id}")

        assert (await staging_store.get(file_id)).promoted_at is None

    async def test_promoting_a_file_already_gone_is_not_an_error(self, staging_store):
        await staging_store.promote(f"never-{uuid.uuid4()}")


class TestSaving:
    """Saving the document a file converts into: started once, its progress kept on
    the file's record, and finished or failed there."""

    async def _reserved(self, staging_store, file_id: str) -> None:
        await TestReserveIds()._parsed(staging_store, file_id)
        await staging_store.reserve_ids(file_id)

    async def test_starting_to_save_marks_the_record_as_saving(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)

        started = await staging_store.start_saving(file_id)

        staged = await staging_store.get(file_id)
        assert started is True
        processing = staged.processing
        assert (processing.stage, processing.status) == (
            "save",
            models.ProcessingStatus.IN_PROGRESS,
        )
        assert staged.processing.steps.completed == 0

    async def test_a_save_already_under_way_is_not_started_again(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)

        assert await staging_store.start_saving(file_id) is False

    async def test_requests_racing_to_start_a_save_start_it_once(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)

        started = await asyncio.gather(
            *(staging_store.start_saving(file_id) for _ in range(10))
        )

        assert started.count(True) == 1

    async def test_a_finished_save_is_not_started_again(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.promote(file_id)

        assert await staging_store.start_saving(file_id) is False

    async def test_a_failed_save_can_be_started_again(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.fail_saving(file_id, REFUSED_WRITE, UNEXPECTED)

        assert await staging_store.start_saving(file_id) is True
        assert (await staging_store.get(file_id)).processing.error is None

    async def _with_no_update_for(
        self, mongo_database, file_id: str, age: timedelta
    ) -> None:
        await mongo_database[store.COLLECTION_NAME].update_one(
            {"_id": file_id}, {"$set": {"updated_at": datetime.now(UTC) - age}}
        )

    async def test_a_save_with_no_recent_update_can_be_started_again(
        self, staging_store, mongo_database
    ):
        """Nothing is working on it: its job never reached the queue, say. It finishes
        the same document, as its ids stay reserved."""
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.record_save_progress(file_id, 12, 74)
        before = await staging_store.get(file_id)
        await self._with_no_update_for(mongo_database, file_id, timedelta(minutes=11))

        started = await staging_store.start_saving(file_id)

        staged = await staging_store.get(file_id)
        assert started is True
        processing = staged.processing
        assert (processing.stage, processing.status) == (
            "save",
            models.ProcessingStatus.IN_PROGRESS,
        )
        assert staged.processing.steps.completed == 0
        assert staged.processing.steps.total is None
        assert staged.document_id == before.document_id
        assert staged.version_id == before.version_id

    async def test_a_save_updated_recently_is_not_started_again(
        self, staging_store, mongo_database
    ):
        """A delivery can wait out a visibility timeout of two minutes between updates."""
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await self._with_no_update_for(mongo_database, file_id, timedelta(minutes=9))

        assert await staging_store.start_saving(file_id) is False

    async def test_requests_racing_to_restart_a_stale_save_restart_it_once(
        self, staging_store, mongo_database
    ):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await self._with_no_update_for(mongo_database, file_id, timedelta(minutes=11))

        started = await asyncio.gather(
            *(staging_store.start_saving(file_id) for _ in range(10))
        )

        assert started.count(True) == 1

    async def test_a_finished_save_is_never_started_again_however_old(
        self, staging_store, mongo_database
    ):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.promote(file_id)
        await self._with_no_update_for(mongo_database, file_id, timedelta(hours=3))

        assert await staging_store.start_saving(file_id) is False

    async def test_a_file_without_reserved_ids_is_not_saved(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await TestReserveIds()._parsed(staging_store, file_id)

        assert await staging_store.start_saving(file_id) is False

    async def test_progress_is_kept_on_the_record(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)

        await staging_store.record_save_progress(file_id, 12, 74)

        staged = await staging_store.get(file_id)
        assert (staged.processing.steps.completed, staged.processing.steps.total) == (
            12,
            74,
        )

    async def test_a_failed_save_keeps_its_reason(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)

        await staging_store.fail_saving(file_id, REFUSED_WRITE, UNEXPECTED)

        staged = await staging_store.get(file_id)
        processing = staged.processing
        assert (processing.stage, processing.status) == (
            "save",
            models.ProcessingStatus.FAILED,
        )
        assert staged.processing.error.message == REFUSED_WRITE
        assert staged.processing.error.code == UNEXPECTED

    async def test_starting_a_save_again_clears_its_error(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.fail_saving(
            file_id, "The guide has pictures...", UNSUPPORTED
        )

        await staging_store.start_saving(file_id)

        staged = await staging_store.get(file_id)

        assert staged.processing.error is None

    async def test_starting_a_save_keeps_its_record_for_the_retention_again(
        self, staging_store, mongo_database
    ):
        """So a save started near the record's expiry can still be followed to its end."""
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        records = mongo_database[store.COLLECTION_NAME]
        await records.update_one(
            {"_id": file_id},
            {"$set": {"expires_at": datetime.now(UTC) + timedelta(minutes=1)}},
        )

        await staging_store.start_saving(file_id)

        raw = await records.find_one({"_id": file_id})
        assert raw["expires_at"] == raw["updated_at"] + timedelta(
            seconds=RETENTION_SECONDS
        )

    async def test_a_finished_save_stays_complete_when_an_overlapping_delivery_fails(
        self, staging_store
    ):
        """SQS can deliver a message twice at once: the guide exists whichever fails."""
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.promote(file_id)

        await staging_store.fail_saving(file_id, REFUSED_WRITE, UNEXPECTED)

        staged = await staging_store.get(file_id)
        processing = staged.processing
        assert (processing.stage, processing.status) == (
            "save",
            models.ProcessingStatus.COMPLETE,
        )
        assert staged.processing.error is None

    async def test_a_save_completed_after_an_overlapping_delivery_failed_has_no_error(
        self, staging_store
    ):
        """The other order: once the guide exists, the failure no longer stands."""
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)
        await staging_store.fail_saving(file_id, REFUSED_WRITE, UNEXPECTED)

        await staging_store.promote(file_id)

        staged = await staging_store.get(file_id)
        processing = staged.processing
        assert (processing.stage, processing.status) == (
            "save",
            models.ProcessingStatus.COMPLETE,
        )
        assert staged.processing.error is None

    async def test_promoting_the_file_marks_its_save_complete(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)

        await staging_store.promote(file_id)

        staged = await staging_store.get(file_id)
        processing = staged.processing
        assert (processing.stage, processing.status) == (
            "save",
            models.ProcessingStatus.COMPLETE,
        )
        assert staged.promoted_at is not None

    async def test_a_failed_save_keeps_the_problems_found(self, staging_store):
        file_id = f"save-{uuid.uuid4()}"
        await self._reserved(staging_store, file_id)
        await staging_store.start_saving(file_id)

        await staging_store.fail_saving(
            file_id, "The guide has pictures...", UNSUPPORTED, (UNSUPPORTED_WMF,)
        )

        staged = await staging_store.get(file_id)
        assert staged.processing.error.problems == (UNSUPPORTED_WMF,)


class TestARecordWrittenBeforeProcessingWasKept:
    @pytest.fixture
    def stage(self, mongo_database):
        async def _stage(age: timedelta = timedelta(), **fields) -> str:
            file_id = f"legacy-{uuid.uuid4()}"
            now = datetime.now(UTC)
            await mongo_database[store.COLLECTION_NAME].insert_one(
                {
                    "_id": file_id,
                    "path": f"upload/{file_id}",
                    "created_at": now - age,
                    "updated_at": now - age,
                    "expires_at": now + timedelta(hours=1),
                    "parsing_status": "complete",
                    **fields,
                }
            )
            return file_id

        return _stage

    @pytest.fixture
    def stage_saving(self, stage):
        async def _stage_saving(status: str, age: timedelta = timedelta()) -> str:
            return await stage(
                age,
                document_id=uuid.uuid7(),
                version_id=uuid.uuid7(),
                saving_status=status,
                save_steps_completed=1,
                save_steps_total=3,
                save_error=REFUSED_WRITE if status == "failed" else None,
            )

        return _stage_saving

    async def test_parsed_can_be_submitted(self, staging_store, stage):
        file_id = await stage()

        reserved = await staging_store.reserve_ids(file_id)
        started = await staging_store.start_saving(file_id)

        assert reserved.document_id is not None
        assert started is True

    async def test_not_parsed_has_no_ids_reserved(self, staging_store, stage):
        file_id = await stage(parsing_status="failed", parse_error="not a .docx")

        assert await staging_store.reserve_ids(file_id) is None

    @pytest.mark.parametrize(
        ("status", "age", "expected"),
        [
            ("failed", timedelta(), True),
            ("in_progress", timedelta(), False),
            ("in_progress", timedelta(minutes=11), True),
            ("complete", timedelta(hours=1), False),
        ],
        ids=["failed", "under way", "stale", "finished"],
    )
    async def test_its_save_starts_again_only_if_failed_or_stale(
        self, staging_store, stage_saving, status, age, expected
    ):
        file_id = await stage_saving(status, age)

        assert await staging_store.start_saving(file_id) is expected

    async def test_its_save_under_way_can_be_followed_to_its_end(
        self, staging_store, stage_saving
    ):
        file_id = await stage_saving("in_progress")

        await staging_store.record_save_progress(file_id, 2, 3)
        following = await staging_store.get(file_id)
        await staging_store.promote(file_id)
        finished = await staging_store.get(file_id)

        assert following.processing == models.Processing(
            models.ProcessingStage.SAVE,
            models.ProcessingStatus.IN_PROGRESS,
            steps=models.ProcessingSteps(completed=2, total=3),
        )
        assert finished.processing.status == models.ProcessingStatus.COMPLETE

    async def test_its_finished_save_stays_complete_when_a_delivery_fails(
        self, staging_store, stage_saving
    ):
        file_id = await stage_saving("complete")

        await staging_store.fail_saving(file_id, REFUSED_WRITE, UNEXPECTED)

        staged = await staging_store.get(file_id)
        assert staged.processing.status == models.ProcessingStatus.COMPLETE


class TestGetMany:
    async def test_answers_those_that_are_staged_by_id(self, staging_store):
        first, second = f"file-{uuid.uuid4()}", f"file-{uuid.uuid4()}"
        await staging_store.claim(first, "upload/first")
        await staging_store.claim(second, "upload/second")

        found = await staging_store.get_many([first, second, "never-staged"])

        assert {file_id: staged.path for file_id, staged in found.items()} == {
            first: "upload/first",
            second: "upload/second",
        }

    async def test_asks_for_nothing_when_given_nothing(self, staging_store):
        assert await staging_store.get_many([]) == {}


class TestClaimingALink:
    """A save of a new guide claims its source link, so that no other file's can."""

    @pytest.fixture(autouse=True)
    async def _indexes(self, staging_store):
        await staging_store.ensure_indexes()

    @pytest.fixture
    def link(self) -> str:
        return f"https://defra.sharepoint.com/{uuid.uuid4()}.docx"

    async def _reserved(self, staging_store) -> str:
        file_id = f"link-{uuid.uuid4()}"
        await TestReserveIds()._parsed(staging_store, file_id)
        await staging_store.reserve_ids(file_id)

        return file_id

    async def test_files_racing_to_claim_a_link_claim_it_once(
        self, staging_store, link
    ):
        file_ids = [await self._reserved(staging_store) for _ in range(5)]

        outcomes = await asyncio.gather(
            *(staging_store.start_saving(each, claimed_link=link) for each in file_ids),
            return_exceptions=True,
        )

        refused = [each for each in outcomes if each is not True]
        assert len(refused) == 4
        assert all(
            isinstance(each, guidance_errors.LinkClaimedError) for each in refused
        )

    async def test_a_failed_save_gives_its_claim_up(self, staging_store, link):
        first = await self._reserved(staging_store)
        second = await self._reserved(staging_store)
        await staging_store.start_saving(first, claimed_link=link)
        await staging_store.fail_saving(first, REFUSED_WRITE, UNEXPECTED)

        assert await staging_store.start_saving(second, claimed_link=link) is True

    async def test_a_save_that_failed_once_committed_keeps_its_claim(
        self, staging_store, link
    ):
        first = await self._reserved(staging_store)
        second = await self._reserved(staging_store)
        await staging_store.start_saving(first, claimed_link=link)
        await staging_store.fail_saving(
            first, REFUSED_WRITE, UNEXPECTED, committed=True
        )

        with pytest.raises(guidance_errors.LinkClaimedError):
            await staging_store.start_saving(second, claimed_link=link)

        assert await staging_store.start_saving(first, claimed_link=link) is True

    async def test_a_finished_save_keeps_its_claim(self, staging_store, link):
        first = await self._reserved(staging_store)
        second = await self._reserved(staging_store)
        await staging_store.start_saving(first, claimed_link=link)
        await staging_store.promote(first)

        with pytest.raises(guidance_errors.LinkClaimedError):
            await staging_store.start_saving(second, claimed_link=link)

    async def test_saves_that_claim_no_link_do_not_clash(self, staging_store):
        file_ids = [await self._reserved(staging_store) for _ in range(2)]

        started = [await staging_store.start_saving(each) for each in file_ids]

        assert started == [True, True]

    async def test_finds_the_links_claimed(self, staging_store, link):
        file_id = await self._reserved(staging_store)
        await staging_store.start_saving(file_id, claimed_link=link)

        found = await staging_store.claimed_links([link, f"{link}-unclaimed"])

        assert found == {link}
