"""Importing a batch from its zip file, from cdp-uploader's callback on."""

from __future__ import annotations

import datetime as dt
import uuid

from app.guidance.documents.staging import store as staging_store
from app.guide_batches import store
from tests.fixtures import cdp_uploader, guide_bundles, word_documents
from tests.integration.guide_batches import batches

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

    async def test_gives_each_guide_ids_of_its_own(self, hub):
        content = guide_bundles.bundle(_named("First"), _named("Second"))

        batch = await batches.imported(hub, content)

        stored = await hub.database[store.BATCHES].find_one({"_id": batch["fileId"]})
        minted = {guide[key] for guide in stored["guides"] for key in _MINTED}
        assert len(minted) == 4
        assert batch["fileId"] not in minted
        assert {uuid.UUID(each).version for each in minted} == {4}

    async def test_keeps_its_staged_documents_as_long_as_the_batch(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))

        staged = await hub.database[staging_store.COLLECTION_NAME].find_one(
            {"_id": batch["guides"][0]["fileId"]}
        )
        kept_for = staged["expires_at"] - staged["created_at"]

        assert staged["batch_id"] == batch["fileId"]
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
        file_id = str(uuid.uuid4())
        entry = cdp_uploader.uploaded_file_entry(file_id, s3_key=f"gone/{file_id}")

        await batches.called_back(hub, entry)

        batch = await batches.settled(hub, file_id)
        assert _codes(batch) == ["unexpected"]

    async def test_with_no_update_for_a_while_is_failed(self, hub):
        file_id = await batches.claimed(hub)
        an_hour_ago = dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=1)
        await hub.database[store.BATCHES].update_one(
            {"_id": file_id}, {"$set": {"updatedAt": an_hour_ago}}
        )

        batch = await batches.read(hub, file_id)
        listed = (await hub.http.get(batches.BATCHES)).json()["batches"]

        [summary] = [each for each in listed if each["fileId"] == file_id]
        assert batch["status"] == "failed"
        assert _codes(batch) == ["unexpected"]
        assert (summary["status"], summary["problemCount"]) == ("failed", 1)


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
    async def test_made_again_changes_nothing(self, hub):
        entry = batches.delivered(hub, guide_bundles.bundle(_named("Claims")))
        await batches.called_back(hub, entry)
        batch = await batches.settled(hub, entry["fileId"])

        response = await batches.called_back(hub, entry)

        assert response.status_code == 202
        assert await batches.read(hub, entry["fileId"]) == batch

    async def test_for_a_refused_file_makes_no_batch(self, hub):
        entry = cdp_uploader.rejected_file_entry(file_id=str(uuid.uuid4()))

        response = await batches.called_back(hub, entry)

        read = await hub.http.get(f"{batches.BATCHES}/{entry['fileId']}")
        assert response.status_code == 204
        assert read.status_code == 404

    async def test_with_no_file_makes_no_batch(self, hub):
        response = await batches.called_back(hub)

        assert response.status_code == 204
