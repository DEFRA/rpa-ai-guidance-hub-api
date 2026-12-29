"""Batches of guides, in a real MongoDB (testcontainers)."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from app.guidance import ids as guidance_ids
from app.guide_batches import models, store


@pytest.fixture
async def database(mongo_database):
    await store.ensure_indexes(mongo_database)
    return mongo_database


RETENTION = dt.timedelta(hours=24)


class TestClaimingABatch:
    async def test_it_is_processing_and_expires_after_its_retention(self, database):
        file_id = str(uuid.uuid4())

        claimed = await store.claim(database, file_id, retention=RETENTION)

        batch = await store.find(database, file_id)
        assert claimed
        assert batch.file_id == file_id
        assert batch.status is models.BatchStatus.PROCESSING
        assert batch.expires_at - batch.created_at == RETENTION

    async def test_a_repeated_callback_does_not_claim_it_again(self, database):
        file_id = str(uuid.uuid4())
        await store.claim(database, file_id, retention=RETENTION)
        first = await store.find(database, file_id)

        claimed = await store.claim(database, file_id, retention=RETENTION)

        assert not claimed
        assert await store.find(database, file_id) == first

    async def test_mongo_removes_it_once_it_expires(self, database):
        indexes = await database[store.BATCHES].index_information()

        assert indexes["expiresAt_1"]["expireAfterSeconds"] == 0

    async def test_one_never_uploaded_is_not_found(self, database):
        assert await store.find(database, str(uuid.uuid4())) is None

    async def test_an_expired_one_mongo_has_yet_to_remove_is_not_found(self, database):
        file_id = str(uuid.uuid4())
        await store.claim(database, file_id, retention=-RETENTION)

        assert await store.find(database, file_id) is None


class TestListingBatches:
    async def test_they_are_newest_first(self, database):
        older, newer = str(uuid.uuid4()), str(uuid.uuid4())
        await store.claim(database, older, retention=RETENTION)
        await store.claim(database, newer, retention=RETENTION)
        await database[store.BATCHES].update_one(
            {"_id": older},
            {"$set": {"createdAt": dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=1)}},
        )

        listed = [batch.file_id for batch in await store.list_batches(database)]

        assert [each for each in listed if each in {older, newer}] == [newer, older]

    async def test_an_expired_one_mongo_has_yet_to_remove_is_left_out(self, database):
        expired, current = str(uuid.uuid4()), str(uuid.uuid4())
        await store.claim(database, expired, retention=-RETENTION)
        await store.claim(database, current, retention=RETENTION)

        listed = {batch.file_id for batch in await store.list_batches(database)}

        assert current in listed
        assert expired not in listed


class TestABatchAsStored:
    def test_its_guides_and_problems_are_read_back_as_they_were(self):
        now = dt.datetime.now(tz=dt.UTC)
        batch = models.GuideBatch(
            file_id="zip-1",
            status=models.BatchStatus.FAILED,
            created_at=now,
            updated_at=now,
            expires_at=now,
            guides=(
                models.BatchGuide(
                    file="Claims.docx",
                    upload_id="upload-1",
                    file_id="file-1",
                    version_number="1.0",
                    source_link="https://example.sharepoint.com/Claims.docx",
                    metadata={"schemes": []},
                    replaces=models.ReplacedVersion(
                        guidance_ids.new_document_id(),
                        guidance_ids.new_version_id(),
                        "Claims",
                        "0.9",
                    ),
                ),
            ),
            problems=(
                models.Problem(
                    models.ProblemCode.FILE_MISSING, "Not in the zip", "Claims.docx"
                ),
            ),
        )

        assert models.GuideBatch.from_document(batch.to_document()) == batch
