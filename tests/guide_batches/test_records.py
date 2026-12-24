"""Batches of guides, in a real MongoDB (testcontainers)."""

from __future__ import annotations

import datetime as dt

import pytest

from app.guidance import ids as guidance_ids
from app.guide_batches import ids, models, records


@pytest.fixture
async def database(mongo_database):
    await records.ensure_indexes(mongo_database)
    return mongo_database


async def _created(database) -> models.GuideBatch:
    return await records.create(
        database,
        created_by_id="user-1",
        created_by_display_name="Dev User",
        retention=dt.timedelta(hours=24),
    )


class TestCreatingABatch:
    async def test_it_awaits_its_upload_and_expires_after_its_retention(self, database):
        batch = await _created(database)

        assert batch.status is models.BatchStatus.AWAITING_UPLOAD
        assert batch.expires_at - batch.created_at == dt.timedelta(hours=24)
        assert batch.id.version == 7

    async def test_it_is_found_again_as_it_was_made(self, database):
        batch = await _created(database)

        found = await records.find(database, batch.id)

        assert found.id == batch.id
        assert found.created_by_display_name == "Dev User"
        # Mongo keeps milliseconds.
        assert abs(found.expires_at - batch.expires_at) < dt.timedelta(milliseconds=1)

    async def test_mongo_removes_it_once_it_expires(self, database):
        indexes = await database[records.BATCHES].index_information()

        assert indexes["expiresAt_1"]["expireAfterSeconds"] == 0

    async def test_one_never_created_is_not_found(self, database):
        assert await records.find(database, ids.new_batch_id()) is None


class TestABatchAsStored:
    def test_its_guides_and_problems_are_read_back_as_they_were(self):
        now = dt.datetime.now(tz=dt.UTC)
        batch = models.GuideBatch(
            id=ids.new_batch_id(),
            status=models.BatchStatus.FAILED,
            created_by_id="user-1",
            created_at=now,
            updated_at=now,
            expires_at=now,
            cdp_file_id="zip-1",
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
