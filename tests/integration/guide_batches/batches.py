"""Uploading a batch as the UI and cdp-uploader do, for tests."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

from app import config
from app.guidance import schemas, service
from app.guide_batches import store
from tests.fixtures import cdp_uploader

BATCHES = "/guides/staging/batches"
ADMIN = {"id": "user-1", "displayName": "Dev User"}


async def claimed(hub) -> str:
    """The id of a batch that nothing has imported yet."""
    file_id = str(uuid.uuid4())
    await store.claim(hub.database, file_id, retention=dt.timedelta(hours=24))

    return file_id


async def read(hub, file_id: str) -> dict[str, Any]:
    return (await hub.http.get(f"{BATCHES}/{file_id}")).json()


async def called_back(hub, *entries: dict[str, Any]) -> Any:
    return await hub.http.post(
        f"{BATCHES}/callback",
        json=cdp_uploader.cdp_callback_payload(list(entries)),
    )


def delivered(hub, content: bytes) -> dict[str, Any]:
    """The file as cdp-uploader names it, once it has put `content` in the bucket."""
    file_id = str(uuid.uuid4())
    key = f"{uuid.uuid4()}/{file_id}"
    hub.s3.put_object(
        Bucket=config.get_config().source_docs_s3_bucket, Key=key, Body=content
    )

    return cdp_uploader.uploaded_file_entry(file_id, s3_key=key)


async def imported(hub, content: bytes) -> dict[str, Any]:
    """The batch made from the zip file `content`, once it has been imported."""
    entry = delivered(hub, content)
    await called_back(hub, entry)

    return await settled(hub, entry["fileId"])


async def settled(hub, file_id: str) -> dict[str, Any]:
    """The batch, once it is no longer being imported."""
    for _ in range(500):
        batch = await read(hub, file_id)
        if batch["status"] != "processing":
            return batch

        await asyncio.sleep(0.01)

    message = f"Batch {file_id} is still processing"
    raise AssertionError(message)


async def saved(hub, named: dict[str, Any], content: bytes) -> dict[str, Any]:
    """The hub's guide made from `named`, the only guide of the zip file `content`."""
    batch = await imported(hub, content)
    stored = await store.find(hub.database, batch["fileId"])
    [guide] = stored.guides
    new = schemas.NewDocument.model_validate(
        {
            "source": {"uploadId": guide.upload_id, "fileId": guide.file_id},
            "metadata": guide.metadata,
            "title": guide.title,
            "versionNumber": guide.version_number,
            "sourceLink": named["sourceLink"],
            "createdBy": ADMIN,
        }
    )

    saving = service.SavingService(hub.database, hub.staging, hub.submitter)
    outcome = await saving.save_guide(new, batch_id=stored.file_id)

    return (await hub.http.get(f"/guides/{outcome.staged.document_id}")).json()


async def converted(hub, batch: dict[str, Any], *file_ids: str) -> dict[str, Any]:
    """The answer to converting `file_ids`, or every guide when none are given."""
    chosen = file_ids or [guide["fileId"] for guide in batch["guides"]]
    response = await hub.http.post(
        f"{BATCHES}/{batch['fileId']}/conversions",
        json={"fileIds": list(chosen), "convertedBy": ADMIN},
    )
    assert response.status_code == 202, response.text
    return response.json()
