"""Uploading a batch as the UI and cdp-uploader do, for tests."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app import config
from tests.fixtures import cdp_uploader

BATCHES = "/admin/guide-batches"
ADMIN = {"id": "user-1", "displayName": "Dev User"}


async def created(hub) -> str:
    response = await hub.http.post(BATCHES, json={"createdBy": ADMIN})
    return response.json()["id"]


async def read(hub, batch_id: str) -> dict[str, Any]:
    return (await hub.http.get(f"{BATCHES}/{batch_id}")).json()


async def called_back(hub, batch_id: str, *entries: dict[str, Any]) -> Any:
    return await hub.http.post(
        f"{BATCHES}/{batch_id}/callback",
        json=cdp_uploader.cdp_callback_payload(list(entries)),
    )


def delivered(hub, batch_id: str, content: bytes) -> dict[str, Any]:
    """The file as cdp-uploader names it, once it has put `content` in the bucket."""
    file_id = str(uuid.uuid4())
    key = f"guide-batches/{batch_id}/{uuid.uuid4()}/{file_id}"
    hub.s3.put_object(
        Bucket=config.get_config().source_docs_s3_bucket, Key=key, Body=content
    )
    return cdp_uploader.uploaded_file_entry(file_id, s3_key=key)


async def imported(hub, content: bytes) -> dict[str, Any]:
    """The batch made from the zip file `content`, once it has been imported."""
    batch_id = await created(hub)
    await called_back(hub, batch_id, delivered(hub, batch_id, content))
    return await settled(hub, batch_id)


async def settled(hub, batch_id: str) -> dict[str, Any]:
    """The batch, once it is no longer being imported."""
    for _ in range(500):
        batch = await read(hub, batch_id)
        if batch["status"] != "processing":
            return batch
        await asyncio.sleep(0.01)

    message = f"Batch {batch_id} is still processing"
    raise AssertionError(message)


async def converted(hub, batch: dict[str, Any], *file_ids: str) -> dict[str, Any]:
    """The answer to converting `file_ids`, or every guide when none are given."""
    chosen = file_ids or [guide["fileId"] for guide in batch["guides"]]
    response = await hub.http.post(
        f"{BATCHES}/{batch['id']}/convert",
        json={"fileIds": list(chosen), "convertedBy": ADMIN},
    )
    assert response.status_code == 202, response.text
    return response.json()
