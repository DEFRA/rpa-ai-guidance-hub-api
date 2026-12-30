"""Importing a batch from its zip file, from cdp-uploader's callback on."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid

import pytest

from app.guidance.documents.staging import store as staging_store
from app.guide_batches import bundle, importing, store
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
        stored = await hub.database[store.BATCHES].find_one({"_id": batch["fileId"]})

        assert staged["batch_id"] == batch["fileId"]
        assert staged["expires_at"] == stored["expiresAt"]

    async def test_that_is_too_large_is_not_downloaded(self, hub, monkeypatch):
        monkeypatch.setattr(bundle, "MAX_ZIP_BYTES", 10)
        monkeypatch.delattr(type(hub.s3), "download_fileobj")

        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))

        assert batch["status"] == "failed"
        assert _codes(batch) == ["invalid_zip"]

    async def test_waits_for_the_one_before_it_and_is_kept_updated(
        self, hub, monkeypatch
    ):
        monkeypatch.setattr(importing, "UPDATE_SECONDS", 0.01)
        entry = batches.delivered(hub, guide_bundles.bundle(_named("Claims")))

        async with importing.IMPORT_LOCK:
            await batches.called_back(hub, entry)
            await asyncio.sleep(0.2)
            waiting = await store.find(hub.database, entry["fileId"])

        batch = await batches.settled(hub, entry["fileId"])

        assert waiting.guides == ()
        assert waiting.updated_at > waiting.created_at
        assert batch["status"] == "ready"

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

    async def test_fails_when_its_zip_file_cannot_be_downloaded(self, hub, monkeypatch):
        monkeypatch.delattr(type(hub.s3), "download_fileobj")

        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))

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

    @pytest.mark.parametrize("id_first", [False, True])
    async def test_has_one_source_link_with_and_without_a_guide_id(self, hub, id_first):
        there = _named("There")
        guide = await batches.saved(hub, there, guide_bundles.bundle(there))
        without_id = _named("Without")
        with_id = {
            **_named("With"),
            "guideId": guide["id"],
            "sourceLink": without_id["sourceLink"],
        }
        listed = [with_id, without_id] if id_first else [without_id, with_id]

        batch = await batches.imported(hub, guide_bundles.bundle(*listed))

        [problem] = batch["problems"]
        assert (problem["code"], problem["field"]) == ("duplicate_guide", "sourceLink")
        assert problem["file"] == listed[1]["file"]


class TestAGuideTheHubHas:
    async def test_is_matched_by_its_source_link(self, hub):
        named = _named("Claims")
        guide = await batches.saved(hub, named, guide_bundles.bundle(named))

        batch = await batches.imported(
            hub, guide_bundles.bundle({**named, "versionNumber": "2.0"})
        )

        [matched] = batch["guides"]
        assert matched["action"] == "update"
        assert matched["replaces"]["guideId"] == guide["id"]
        assert matched["replaces"]["versionId"] == guide["versions"][0]["id"]

    async def test_is_matched_by_its_id_before_a_link_to_another(self, hub):
        linked, chosen = _named("Linked"), _named("Chosen")
        await batches.saved(hub, linked, guide_bundles.bundle(linked))
        guide = await batches.saved(hub, chosen, guide_bundles.bundle(chosen))

        batch = await batches.imported(
            hub, guide_bundles.bundle({**linked, "guideId": guide["id"]})
        )

        [matched] = batch["guides"]
        assert matched["replaces"]["guideId"] == guide["id"]
        assert matched["replaces"]["versionId"] == guide["versions"][0]["id"]

    async def test_can_share_a_source_link_when_each_is_given_by_its_id(self, hub):
        first, second = _named("First"), _named("Second")
        guides = [
            await batches.saved(hub, named, guide_bundles.bundle(named))
            for named in (first, second)
        ]
        listed = [
            {**named, "guideId": guide["id"], "sourceLink": first["sourceLink"]}
            for named, guide in zip((first, second), guides, strict=True)
        ]

        batch = await batches.imported(hub, guide_bundles.bundle(*listed))

        assert batch["status"] == "ready"
        assert [each["replaces"]["guideId"] for each in batch["guides"]] == [
            guide["id"] for guide in guides
        ]


class TestAGuideOfABatch:
    @pytest.mark.parametrize("as_version", [False, True])
    async def test_is_not_saved_as_one_uploaded_on_its_own(self, hub, as_version):
        there = _named("There")
        guide = await batches.saved(hub, there, guide_bundles.bundle(there))
        named = _named("Claims")
        batch = await batches.imported(hub, guide_bundles.bundle(named))
        stored = await store.find(hub.database, batch["fileId"])
        new = {
            "source": {
                "uploadId": stored.guides[0].upload_id,
                "fileId": stored.guides[0].file_id,
            },
            "metadata": {},
            "versionNumber": "1.0",
            "sourceLink": named["sourceLink"],
            "createdBy": batches.ADMIN,
        }
        path = "/guides"

        if as_version:
            path = f"/guides/{guide['id']}/versions"
            new["replacesVersionId"] = guide["versions"][0]["id"]

        response = await hub.http.post(path, json=new)

        staged = await hub.staging.get(stored.guides[0].file_id)
        assert response.status_code == 409
        assert batch["fileId"] in response.json()["detail"]
        assert staged.document_id is None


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

    async def test_for_a_file_that_is_not_there_makes_no_batch(self, hub):
        file_id = str(uuid.uuid4())
        entry = cdp_uploader.uploaded_file_entry(file_id, s3_key=f"gone/{file_id}")

        response = await batches.called_back(hub, entry)

        assert response.status_code == 422
        assert await store.find(hub.database, file_id) is None

    async def test_with_another_files_key_does_not_claim_the_batch(self, hub):
        entry = batches.delivered(hub, guide_bundles.bundle(_named("Claims")))
        other = batches.delivered(hub, guide_bundles.bundle(_named("Other")))

        refused = await batches.called_back(
            hub, other, {**entry, "s3Key": other["s3Key"]}
        )
        claimed = [
            await store.find(hub.database, each["fileId"]) for each in (entry, other)
        ]
        accepted = await batches.called_back(hub, entry)

        batch = await batches.settled(hub, entry["fileId"])
        assert refused.status_code == 422
        assert claimed == [None, None]
        assert accepted.status_code == 202
        assert batch["status"] == "ready"

    async def test_with_no_file_makes_no_batch(self, hub):
        response = await batches.called_back(hub)

        assert response.status_code == 204
