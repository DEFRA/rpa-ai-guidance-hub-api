"""Importing a batch from its zip file, from cdp-uploader's callback on."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from app.guidance.documents.staging import store as staging_store
from app.guide_batches import records
from tests.fixtures import cdp_uploader, guide_bundles, word_documents
from tests.guide_batches import batches

_MINTED = ("uploadId", "fileId")


def _named(name: str) -> dict:
    """A guide with a source link no other test's guide has."""
    return guide_bundles.guide(f"{name} {uuid.uuid4()}.docx")


def _codes(batch: dict) -> list[str]:
    return [problem["code"] for problem in batch["problems"]]


class TestAnImportedBatch:
    async def test_is_ready_with_every_guide_staged(self, hub):
        first, second = _named("First"), _named("Second")

        batch = await batches.imported(hub, guide_bundles.bundle(first, second))

        assert batch["status"] == "ready"
        assert batch["problems"] == []
        assert [guide["file"] for guide in batch["guides"]] == [
            first["file"],
            second["file"],
        ]
        for guide in batch["guides"]:
            assert guide["action"] == "new"
            assert guide["processing"]["stage"] == "parse"
            assert guide["processing"]["status"] == "complete"
            assert guide["guideId"] is None

    async def test_gives_each_guide_ids_of_its_own_and_keeps_the_zip_files(self, hub):
        batch_id = await batches.created(hub)
        content = guide_bundles.bundle(_named("First"), _named("Second"))
        entry = batches.delivered(hub, batch_id, content)

        await batches.called_back(hub, batch_id, entry)
        await batches.settled(hub, batch_id)

        stored = await hub.database[records.BATCHES].find_one(
            {"_id": uuid.UUID(batch_id)}
        )
        minted = {guide[key] for guide in stored["guides"] for key in _MINTED}

        assert stored["cdpFileId"] == entry["fileId"]
        assert len(minted) == 4
        assert {uuid.UUID(each).version for each in minted} == {4}

    async def test_keeps_its_staged_documents_as_long_as_the_batch(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))

        staged = await hub.database[staging_store.COLLECTION_NAME].find_one(
            {"_id": batch["guides"][0]["fileId"]}
        )
        kept_for = staged["expires_at"] - staged["created_at"]

        assert staged["batch_id"] == uuid.UUID(batch["id"])
        assert kept_for == dt.timedelta(hours=24)

    async def test_that_was_refused_stages_nothing(self, hub):
        content = guide_bundles.zipped(
            {"manifest.json": guide_bundles.manifest(_named("Missing"))}
        )

        batch = await batches.imported(hub, content)

        assert batch["status"] == "failed"
        assert _codes(batch) == ["file_missing"]
        assert batch["guides"] == []

    async def test_fails_when_one_document_cannot_be_converted(self, hub):
        good, bad = _named("Good"), _named("Bad")
        content = guide_bundles.zipped(
            {
                "manifest.json": guide_bundles.manifest(good, bad),
                good["file"]: word_documents.minimal(),
                bad["file"]: word_documents.not_a_word_document(),
            }
        )

        batch = await batches.imported(hub, content)

        assert batch["status"] == "failed"
        assert _codes(batch) == ["unsupported_document"]
        assert batch["problems"][0]["file"] == bad["file"]
        assert batch["guides"][1]["processing"]["error"]["code"] == (
            "not_a_word_document"
        )

    async def test_fails_when_its_zip_file_is_gone(self, hub):
        batch_id = await batches.created(hub)
        entry = cdp_uploader.uploaded_file_entry(
            s3_key=f"guide-batches/{batch_id}/gone"
        )

        await batches.called_back(hub, batch_id, entry)

        batch = await batches.settled(hub, batch_id)
        assert _codes(batch) == ["unexpected"]

    async def test_with_no_update_for_a_while_is_failed(self, hub):
        batch_id = await batches.created(hub)
        an_hour_ago = dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=1)
        await hub.database[records.BATCHES].update_one(
            {"_id": uuid.UUID(batch_id)},
            {"$set": {"status": "processing", "updatedAt": an_hour_ago}},
        )

        batch = await batches.read(hub, batch_id)

        assert batch["status"] == "failed"
        assert _codes(batch) == ["unexpected"]


class TestABatchThatCannotBeMatched:
    async def test_names_a_guide_the_hub_does_not_have(self, hub):
        named = guide_bundles.guide("Claims.docx", guideId=str(uuid.uuid7()))

        batch = await batches.imported(hub, guide_bundles.bundle(named))

        assert [problem["code"] for problem in batch["problems"]] == ["unknown_guide"]

    async def test_has_two_documents_for_one_source_link(self, hub):
        first = guide_bundles.guide("First.docx")
        second = guide_bundles.guide("Second.docx")
        second["sourceLink"] = first["sourceLink"]

        batch = await batches.imported(hub, guide_bundles.bundle(first, second))

        [problem] = batch["problems"]
        assert (problem["code"], problem["field"]) == ("duplicate_guide", "sourceLink")


class TestTheCallback:
    async def test_for_a_batch_never_created_is_not_found(self, hub):
        response = await batches.called_back(
            hub, str(uuid.uuid7()), cdp_uploader.uploaded_file_entry()
        )

        assert response.status_code == 404

    async def test_made_again_changes_nothing(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))

        response = await batches.called_back(
            hub, batch["id"], batches.delivered(hub, batch["id"], b"another")
        )

        assert response.status_code == 202
        assert await batches.read(hub, batch["id"]) == batch

    @pytest.mark.parametrize(
        "entries",
        [
            [cdp_uploader.rejected_file_entry()],
            [],
            # Delivered somewhere other than the batch's own folder.
            [cdp_uploader.uploaded_file_entry()],
        ],
        ids=["virus", "no file", "another folder"],
    )
    async def test_without_the_batchs_zip_file_fails_the_batch(self, hub, entries):
        batch_id = await batches.created(hub)

        response = await batches.called_back(hub, batch_id, *entries)

        batch = await batches.read(hub, batch_id)
        assert response.status_code == 202
        assert batch["status"] == "failed"
        assert _codes(batch) == ["upload_refused"]
