"""The API with a real MongoDB, S3 in memory, and the queue's stand-in, which gives each
save at once to the real handler."""

from __future__ import annotations

import types

import httpx2
import pytest

import app.entrypoints.fastapi
from app import config
from app.common import mongo, s3
from app.guidance import conversion, service
from app.guidance import records as guidance_records
from app.guidance import router as guidance_router
from app.guidance.documents.staging import router as staging_router
from app.guide_batches import store
from tests.fakes import search_index as fake_search_index
from tests.fakes import submitter as fake_submitter


@pytest.fixture
def s3_client(moto_s3):
    settings = config.get_config()

    for bucket in (settings.source_docs_s3_bucket, settings.managed_docs_s3_bucket):
        moto_s3.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )

    return moto_s3


@pytest.fixture
async def hub(mongo_database, s3_client):
    """The API's client, and what is behind it."""
    await store.ensure_indexes(mongo_database)
    await guidance_records.ensure_indexes(mongo_database)

    staging = staging_router.get_staging_store(mongo_database)
    await staging.ensure_indexes()
    search_index = fake_search_index.InMemorySearchIndex()
    submitter = fake_submitter.InMemorySubmitter(
        conversion.ConversionHandler(
            mongo_database,
            staging,
            service.GuidanceService(s3_client=s3_client),
            search_index,
            s3_client=s3_client,
        )
    )

    fastapi_app = app.entrypoints.fastapi.app
    fastapi_app.dependency_overrides[mongo.get_db] = lambda: mongo_database
    fastapi_app.dependency_overrides[s3.get_s3_client] = lambda: s3_client
    fastapi_app.dependency_overrides[guidance_router.get_conversion_submitter] = (
        lambda: submitter
    )

    transport = httpx2.ASGITransport(app=fastapi_app)
    async with httpx2.AsyncClient(
        transport=transport, base_url="http://test"
    ) as http_client:
        yield types.SimpleNamespace(
            http=http_client,
            database=mongo_database,
            staging=staging,
            submitter=submitter,
            search_index=search_index,
            s3=s3_client,
        )

    fastapi_app.dependency_overrides.clear()
