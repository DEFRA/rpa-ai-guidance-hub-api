"""Starting the save of a staged upload: what `SavingService` answers and refuses, with
a real MongoDB and a stand-in for the queue."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from app.guidance import errors, ids, models, records, schemas, service
from app.guidance.documents.staging import models as staging_models
from app.guidance.documents.staging import store as staging_store
from app.guidance.parsing import models as parsing_models
from tests.fakes import submitter as fake_submitter


@pytest.fixture
def staging(mongo_database) -> staging_store.MongoStagingStore:
    return staging_store.MongoStagingStore(mongo_database, retention_seconds=14400)


@pytest.fixture
def submitter() -> fake_submitter.InMemorySubmitter:
    return fake_submitter.InMemorySubmitter()


@pytest.fixture
def saving(mongo_database, staging, submitter) -> service.SavingService:
    return service.SavingService(mongo_database, staging, submitter)


def _upload() -> dict[str, str]:
    return {"uploadId": str(uuid.uuid4()), "fileId": str(uuid.uuid4())}


async def _staged(staging) -> dict[str, str]:
    """An upload whose file is staged and parsed."""
    upload = _upload()
    file_id = upload["fileId"]

    await staging.claim(file_id, f"{upload['uploadId']}/{file_id}")
    await staging.mark_complete(
        file_id, parsing_models.MinimalDocumentInfo(title="Claims guide")
    )

    return upload


def _new_guide(upload: dict[str, str]) -> schemas.NewDocument:
    return schemas.NewDocument.model_validate(
        {"source": upload, "metadata": {}, "versionNumber": "1.0"}
    )


def _new_version(
    upload: dict[str, str], replaces: ids.VersionId | None = None
) -> schemas.NewVersion:
    return schemas.NewVersion.model_validate(
        {
            "source": upload,
            "metadata": {},
            "versionNumber": "2.0",
            "replacesVersionId": replaces or ids.new_version_id(),
        }
    )


async def _guide_in_hub(database, upload: dict[str, str]) -> models.Version:
    """The first version of a guide saved from `upload`."""
    new = _new_guide(upload)
    now = dt.datetime.now(tz=dt.UTC)
    stored = models.StoredDocument(
        document_id=ids.new_document_id(),
        version_id=ids.new_version_id(),
        content="s3://docs/content.md",
        title="Claims guide",
        sections=1,
        images=0,
    )

    version = await records.create_version(database, new.version_for(stored, now))
    await records.create(database, new.document_for(stored.document_id, now))

    return version


def _only_job(submitter) -> schemas.ConversionJob:
    [sent] = submitter.sent
    return schemas.ConversionJob.model_validate_json(sent)


class TestSavingAGuide:
    async def test_answers_the_save_it_started(self, saving, staging, submitter):
        upload = await _staged(staging)

        outcome = await saving.save_guide(_new_guide(upload))

        job = _only_job(submitter)
        assert isinstance(outcome, service.Saving)
        assert outcome.staged.processing.stage is staging_models.ProcessingStage.SAVE
        assert outcome.staged.document_id == job.document_id
        assert outcome.staged.version_id == job.version_id

    async def test_again_follows_the_save_under_way(self, saving, staging, submitter):
        new = _new_guide(await _staged(staging))
        first = await saving.save_guide(new)

        again = await saving.save_guide(new)

        assert again == first
        assert len(submitter.sent) == 1

    async def test_that_is_saved_already_answers_the_guide(
        self, saving, mongo_database, submitter
    ):
        upload = _upload()
        version = await _guide_in_hub(mongo_database, upload)

        outcome = await saving.save_guide(_new_guide(upload))

        assert outcome == service.Saved(version.document_id)
        assert submitter.sent == []


class TestSavingAVersion:
    async def test_starts_its_save_into_the_guide(
        self, saving, mongo_database, staging, submitter
    ):
        latest = await _guide_in_hub(mongo_database, _upload())
        new = _new_version(await _staged(staging), replaces=latest.id)

        outcome = await saving.save_version(latest.document_id, new)

        job = _only_job(submitter)
        assert isinstance(outcome, service.Saving)
        assert outcome.staged.document_id == latest.document_id
        assert (job.document_id, job.follows) == (latest.document_id, latest.id)

    async def test_that_is_saved_already_answers_the_guide(
        self, saving, mongo_database, submitter
    ):
        upload = _upload()
        version = await _guide_in_hub(mongo_database, upload)

        outcome = await saving.save_version(version.document_id, _new_version(upload))

        assert outcome == service.Saved(version.document_id)
        assert submitter.sent == []


class TestARefusedSave:
    async def test_is_of_a_file_never_staged(self, saving):
        new = _new_guide(_upload())

        with pytest.raises(errors.NotStagedError):
            await saving.save_guide(new)

    async def test_is_of_a_file_from_another_upload(self, saving, staging):
        upload = await _staged(staging)
        new = _new_guide({**upload, "uploadId": str(uuid.uuid4())})

        with pytest.raises(errors.NotInUploadError):
            await saving.save_guide(new)

    async def test_is_of_a_file_still_being_parsed(self, saving, staging):
        upload = _upload()
        await staging.claim(
            upload["fileId"], f"{upload['uploadId']}/{upload['fileId']}"
        )
        new = _new_guide(upload)

        with pytest.raises(errors.NotParsedError):
            await saving.save_guide(new)

    async def test_is_of_a_new_guide_from_a_version_of_another(
        self, saving, mongo_database, staging
    ):
        guide = await _guide_in_hub(mongo_database, _upload())
        upload = await _staged(staging)
        await staging.reserve_ids(upload["fileId"], guide.document_id)
        new = _new_guide(upload)

        with pytest.raises(errors.ReservedElsewhereError):
            await saving.save_guide(new)

    async def test_is_of_a_version_from_a_file_reserved_for_another_guide(
        self, saving, mongo_database, staging
    ):
        guide = await _guide_in_hub(mongo_database, _upload())
        upload = await _staged(staging)
        await staging.reserve_ids(upload["fileId"])
        new = _new_version(upload, replaces=guide.id)

        with pytest.raises(errors.ReservedElsewhereError):
            await saving.save_version(guide.document_id, new)

    async def test_is_of_a_version_of_no_guide(self, saving, staging):
        new = _new_version(await _staged(staging))
        unknown = ids.new_document_id()

        with pytest.raises(errors.NoSuchGuideError):
            await saving.save_version(unknown, new)

    async def test_names_the_latest_version_when_another_is_replaced(
        self, saving, mongo_database, staging, submitter
    ):
        latest = await _guide_in_hub(mongo_database, _upload())
        new = _new_version(await _staged(staging), replaces=ids.new_version_id())

        with pytest.raises(errors.ReplacedVersionError) as refused:
            await saving.save_version(latest.document_id, new)

        assert refused.value.latest_version_id == latest.id
        assert submitter.sent == []


class TestASaveThatCannotBeSent:
    async def test_is_recorded_as_failed_before_it_is_refused(
        self, saving, staging, submitter
    ):
        upload = await _staged(staging)
        new = _new_guide(upload)
        submitter.refusal = RuntimeError("the queue is out of reach")

        with pytest.raises(errors.NotStartedError) as refused:
            await saving.save_guide(new)

        processing = (await staging.get(upload["fileId"])).processing
        assert refused.value.__cause__ is submitter.refusal
        assert processing.status is staging_models.ProcessingStatus.FAILED
        assert processing.error.code is staging_models.ProcessingErrorCode.NOT_STARTED

    async def test_can_be_started_again(self, saving, staging, submitter):
        new = _new_guide(await _staged(staging))
        submitter.refusal = RuntimeError("the queue is out of reach")
        with pytest.raises(errors.NotStartedError):
            await saving.save_guide(new)
        submitter.refusal = None

        outcome = await saving.save_guide(new)

        assert outcome.staged.document_id == _only_job(submitter).document_id
