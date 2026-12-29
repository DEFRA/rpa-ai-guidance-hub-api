"""Following a batch of guides over HTTP, with a real MongoDB."""

from __future__ import annotations

import datetime as dt
import uuid

import httpx2
import pytest

import app.entrypoints.fastapi
from app.common import mongo
from app.guidance import ids as guidance_ids
from app.guidance.documents.staging import models as staging_models
from app.guidance.documents.staging import router as staging_router
from app.guide_batches import models, store
from tests.fakes import staging_store as fake_staging_store

BATCHES = "/guides/staging/batches"


@pytest.fixture
def staging():
    return fake_staging_store.InMemoryStagingStore()


@pytest.fixture
async def client(mongo_database, staging):
    fastapi_app = app.entrypoints.fastapi.app
    fastapi_app.dependency_overrides[mongo.get_db] = lambda: mongo_database
    fastapi_app.dependency_overrides[staging_router.get_staging_store] = lambda: staging

    transport = httpx2.ASGITransport(app=fastapi_app)
    async with httpx2.AsyncClient(
        transport=transport, base_url="http://test"
    ) as http_client:
        yield http_client

    fastapi_app.dependency_overrides.clear()


def _guide(file_id: str, **details) -> models.BatchGuide:
    return models.BatchGuide(
        **{
            "file": f"{file_id}.docx",
            "upload_id": str(uuid.uuid4()),
            "file_id": file_id,
            "version_number": "2.0",
            "source_link": "https://example.sharepoint.com/Claims.docx",
            "metadata": {"schemes": ["Countryside Stewardship"]},
            **details,
        }
    )


async def _with_guides(database, *guides: models.BatchGuide) -> str:
    file_id = str(uuid.uuid4())
    await store.claim(database, file_id, retention=dt.timedelta(hours=24))
    await database[store.BATCHES].update_one(
        {"_id": file_id},
        {"$set": {"guides": [guide.to_document() for guide in guides]}},
    )
    return file_id


class TestListingBatches:
    async def test_each_says_how_many_guides_and_problems_it_has(
        self, client, mongo_database
    ):
        file_id = await _with_guides(mongo_database, _guide("one"), _guide("two"))

        response = await client.get(BATCHES)

        assert response.status_code == 200
        [batch] = [
            each for each in response.json()["batches"] if each["fileId"] == file_id
        ]
        assert batch["status"] == "processing"
        assert batch["guideCount"] == 2
        assert batch["problemCount"] == 0
        assert batch["createdAt"] < batch["expiresAt"]
        assert "guides" not in batch


class TestReadingABatch:
    async def test_one_never_uploaded_is_not_found(self, client):
        response = await client.get(f"{BATCHES}/{uuid.uuid4()}")

        assert response.status_code == 404

    async def test_one_just_uploaded_is_processing(self, client, mongo_database):
        file_id = await _with_guides(mongo_database)

        response = await client.get(f"{BATCHES}/{file_id}")

        body = response.json()
        assert response.status_code == 200
        assert body["fileId"] == file_id
        assert body["status"] == "processing"
        assert body["guides"] == []
        assert body["problems"] == []

    async def test_each_guide_says_what_converting_it_would_do(
        self, client, mongo_database
    ):
        guide_id = guidance_ids.new_document_id()
        latest = models.ReplacedVersion(
            guide_id, guidance_ids.new_version_id(), "Claims", "1.0"
        )
        file_id = await _with_guides(
            mongo_database,
            _guide("new"),
            _guide("update", replaces=latest),
            _guide("held", replaces=latest, version_number="1.0"),
        )

        guides = (await client.get(f"{BATCHES}/{file_id}")).json()["guides"]

        assert [guide["action"] for guide in guides] == [
            "new",
            "update",
            "already_held",
        ]
        assert guides[0]["replaces"] is None
        assert guides[1]["replaces"]["guideId"] == str(guide_id)
        assert guides[1]["replaces"]["versionNumber"] == "1.0"

    async def test_a_guides_progress_is_its_staging_records(
        self, client, mongo_database, staging
    ):
        now = dt.datetime.now(tz=dt.UTC)
        staging.records["staged"] = staging_models.StagedDocument(
            file_id="staged",
            processing=staging_models.Processing(
                staging_models.ProcessingStage.PARSE,
                staging_models.ProcessingStatus.COMPLETE,
            ),
            path="upload/staged",
            created_at=now,
            updated_at=now,
            title="Read from the document",
        )
        file_id = await _with_guides(
            mongo_database, _guide("staged"), _guide("waiting")
        )

        staged, waiting = (await client.get(f"{BATCHES}/{file_id}")).json()["guides"]

        assert staged["processing"]["status"] == "complete"
        assert staged["title"] == "Read from the document"
        assert staged["guideId"] is None
        assert waiting["processing"] is None
