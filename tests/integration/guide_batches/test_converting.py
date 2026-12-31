"""Matching a batch with the guides in the hub, and converting the guides chosen."""

from __future__ import annotations

import asyncio
import contextlib
import uuid

import pytest

from app import config
from app.guidance import records, source_links
from app.guidance.documents.staging import store as staging_store
from app.search import search_service
from tests.fixtures import guide_bundles
from tests.integration.guide_batches import batches


def _named(name: str, **details) -> dict:
    """A guide with a source link no other test's guide has."""
    return guide_bundles.guide(f"{name} {uuid.uuid4()}.docx", **details)


async def _guide_in_hub(hub, guide: dict) -> str:
    """The id of `guide`, once it is converted from a batch of its own."""
    batch = await batches.imported(hub, guide_bundles.bundle(guide))
    answer = await batches.converted(hub, batch)
    return answer["batch"]["guides"][0]["guideId"]


async def _versions(hub, guide_id: str) -> list[str]:
    guide = (await hub.http.get(f"/guides/{guide_id}")).json()
    return [version["versionNumber"] for version in guide["versions"]]


async def _guides_made_with(hub, named: dict) -> list[uuid.UUID]:
    """The ids of the recorded guides with a version that has `named`'s source link."""
    link = source_links.checked(named["sourceLink"]).canonical_link
    versions = await hub.database[records.VERSIONS].distinct(
        records.DOCUMENT_ID, {"sourceLink.canonicalLink": link}
    )

    return await hub.database[records.DOCUMENTS].distinct(
        "_id", {"_id": {"$in": versions}}
    )


class TestConvertingAGuide:
    async def test_saves_it_with_the_manifests_details(self, hub):
        named = _named("Claims", guideTitle="Claims guide")

        guide_id = await _guide_in_hub(hub, named)

        guide = (await hub.http.get(f"/guides/{guide_id}")).json()
        [version] = guide["versions"]
        assert guide["metadata"] == {**guide_bundles.DEFAULTS, "schemeYear": 2026}
        assert guide["source"]["filename"] == named["file"]
        assert version["title"] == "Claims guide"
        assert version["versionNumber"] == "1.0"
        assert version["sourceLink"] == named["sourceLink"]
        assert version["createdBy"] == batches.ADMIN

    async def test_leaves_the_guides_not_chosen(self, hub):
        content = guide_bundles.bundle(_named("Chosen"), _named("Left"))
        batch = await batches.imported(hub, content)
        chosen, left = batch["guides"]

        answer = await batches.converted(hub, batch, chosen["fileId"])

        after = answer["batch"]["guides"]
        assert after[0]["processing"] == {
            **after[0]["processing"],
            "stage": "save",
            "status": "complete",
        }
        assert after[0]["guideId"] is not None
        assert after[1] == left

    async def test_again_does_not_save_it_twice(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))
        first = await batches.converted(hub, batch)

        again = await batches.converted(hub, batch)

        assert again == first
        assert len(hub.submitter.sent) == 1


class TestAGuideTheHubHas:
    async def test_is_given_a_new_version_by_its_source_link(self, hub):
        named = _named("Claims")
        guide_id = await _guide_in_hub(hub, named)

        batch = await batches.imported(
            hub, guide_bundles.bundle({**named, "versionNumber": "2.0"})
        )
        [guide] = batch["guides"]
        answer = await batches.converted(hub, batch)

        assert guide["action"] == "update"
        assert guide["replaces"]["guideId"] == guide_id
        assert guide["replaces"]["versionNumber"] == "1.0"
        assert answer["refused"] == []
        assert await _versions(hub, guide_id) == ["2.0", "1.0"]

    async def test_is_given_a_new_version_by_its_id(self, hub):
        guide_id = await _guide_in_hub(hub, _named("Claims"))
        moved = _named("Moved", guideId=guide_id, versionNumber="2.0")

        batch = await batches.imported(hub, guide_bundles.bundle(moved))
        await batches.converted(hub, batch)

        assert batch["guides"][0]["replaces"]["guideId"] == guide_id
        assert await _versions(hub, guide_id) == ["2.0", "1.0"]

    async def test_with_the_same_version_number_is_already_held(self, hub):
        named = _named("Claims")
        await _guide_in_hub(hub, named)

        batch = await batches.imported(hub, guide_bundles.bundle(named))

        assert batch["guides"][0]["action"] == "already_held"

    async def test_that_changed_since_the_batch_was_matched_is_refused_alone(self, hub):
        named, other = _named("Claims"), _named("Other")
        guide_id = await _guide_in_hub(hub, named)
        batch = await batches.imported(
            hub, guide_bundles.bundle({**named, "versionNumber": "2.0"}, other)
        )
        await _guide_in_hub(hub, {**named, "versionNumber": "3.0"})

        answer = await batches.converted(hub, batch)

        [refusal] = answer["refused"]
        assert refusal["fileId"] == batch["guides"][0]["fileId"]
        assert refusal["reason"] == "guide_changed"
        assert answer["batch"]["guides"][1]["guideId"] is not None
        assert await _versions(hub, guide_id) == ["3.0", "1.0"]

    async def test_made_since_a_new_guide_was_matched_is_not_made_twice(self, hub):
        named = _named("Claims")
        batch = await batches.imported(hub, guide_bundles.bundle(named))
        guide_id = await _guide_in_hub(hub, named)

        answer = await batches.converted(hub, batch)

        assert answer["refused"][0]["reason"] == "guide_changed"
        assert await _versions(hub, guide_id) == ["1.0"]


class TestTwoBatchesWithOneNewGuide:
    """Both uploaded before the hub has the guide."""

    async def _imported_twice(self, hub) -> tuple[dict, dict]:
        content = guide_bundles.bundle(_named("Claims"))

        return await batches.imported(hub, content), await batches.imported(
            hub, content
        )

    async def test_make_it_once_while_the_first_is_queued(self, hub):
        first, second = await self._imported_twice(hub)
        handler, hub.submitter.handler = hub.submitter.handler, None

        started = await batches.converted(hub, first)
        answer = await batches.converted(hub, second)

        [job] = hub.submitter.sent
        await handler(job, last_delivery=True)
        after = [await batches.read(hub, each["fileId"]) for each in (first, second)]
        assert started["refused"] == []
        assert answer["refused"][0]["reason"] == "guide_changed"
        assert [each["guides"][0]["processing"]["stage"] for each in after] == [
            "save",
            "parse",
        ]

    async def test_cannot_import_the_second_while_the_first_is_converting(self, hub):
        named = _named("Claims")
        content = guide_bundles.bundle(named)
        first = await batches.imported(hub, content)
        handler, hub.submitter.handler = hub.submitter.handler, None
        await batches.converted(hub, first)

        during = await batches.imported(hub, content)
        await handler(hub.submitter.sent[0], last_delivery=True)
        after = await batches.imported(hub, content)

        [problem] = during["problems"]
        assert during["status"] == "failed"
        assert (problem["code"], problem["file"], problem["field"]) == (
            "duplicate_guide",
            named["file"],
            "sourceLink",
        )
        assert after["status"] == "ready"
        assert after["guides"][0]["action"] == "already_held"

    async def test_make_it_from_the_second_when_the_first_failed(self, hub):
        first, second = await self._imported_twice(hub)
        hub.submitter.refusal = RuntimeError("the queue is out of reach")
        await batches.converted(hub, first)
        hub.submitter.refusal = None

        answer = await batches.converted(hub, second)
        again = await batches.converted(hub, first)

        assert answer["refused"] == []
        assert answer["batch"]["guides"][0]["guideId"] is not None
        assert again["refused"][0]["reason"] == "guide_changed"


class TestASecondBatchPausedBeforeItClaimsTheLink:
    """It has found no guide with its source link, and then the first batch's save of
    that guide runs."""

    @pytest.fixture
    def named(self) -> dict:
        return _named("Claims")

    @pytest.fixture
    async def first(self, hub, named) -> dict:
        return await batches.imported(hub, guide_bundles.bundle(named))

    @pytest.fixture
    async def second(self, hub, named) -> dict:
        return await batches.imported(hub, guide_bundles.bundle(named))

    @pytest.fixture
    def paused(self, hub, second, monkeypatch):
        """Convert the second batch, holding it at its claim until the block ends."""
        reached, resumed = asyncio.Event(), asyncio.Event()
        start_saving = staging_store.MongoStagingStore.start_saving

        async def held(self, file_id, **options) -> bool:
            if file_id == second["guides"][0]["fileId"]:
                reached.set()
                await resumed.wait()

            return await start_saving(self, file_id, **options)

        monkeypatch.setattr(staging_store.MongoStagingStore, "start_saving", held)

        @contextlib.asynccontextmanager
        async def converting():
            async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
                request = tasks.create_task(batches.converted(hub, second))
                await reached.wait()
                yield request
                resumed.set()

        return converting

    async def test_is_refused_when_the_first_failed_after_making_the_guide(
        self, hub, named, first, paused
    ):
        handler, hub.submitter.handler = hub.submitter.handler, None
        await batches.converted(hub, first)
        hub.search_index.failure = search_service.IndexRefusedError("refused")

        async with paused() as request:
            await handler(hub.submitter.sent[0], last_delivery=True)
            hub.submitter.handler = handler

        failed = await batches.read(hub, first["fileId"])
        [refusal] = request.result()["refused"]
        assert failed["guides"][0]["processing"]["status"] == "failed"
        assert refusal["reason"] == "guide_changed"
        assert len(await _guides_made_with(hub, named)) == 1

    async def test_is_refused_when_the_first_could_not_be_sent_again(
        self, hub, named, first, paused
    ):
        hub.search_index.failure = search_service.IndexRefusedError("refused")
        handler, hub.submitter.handler = hub.submitter.handler, None
        await batches.converted(hub, first)

        async with paused() as request:
            await handler(hub.submitter.sent[0], last_delivery=True)
            hub.submitter.refusal = RuntimeError("the queue is out of reach")
            again = await batches.converted(hub, first)
            hub.submitter.refusal = None
            hub.submitter.handler = handler

        assert again["refused"][0]["reason"] == "not_started"
        assert request.result()["refused"][0]["reason"] == "guide_changed"
        assert len(await _guides_made_with(hub, named)) == 1

    async def test_makes_the_guide_when_the_first_failed_before_making_it(
        self, hub, named, first, paused
    ):
        handler, hub.submitter.handler = hub.submitter.handler, None
        await batches.converted(hub, first)
        source = await hub.staging.get(first["guides"][0]["fileId"])
        hub.s3.delete_object(
            Bucket=config.get_config().source_docs_s3_bucket, Key=source.path
        )

        async with paused() as request:
            await handler(hub.submitter.sent[0], last_delivery=True)
            hub.submitter.handler = handler

        answer = request.result()
        assert answer["refused"] == []
        assert [str(each) for each in await _guides_made_with(hub, named)] == [
            answer["batch"]["guides"][0]["guideId"]
        ]


class TestAGuideThatSearchWasNotGiven:
    async def test_is_finished_when_converted_again(self, hub):
        named = _named("Claims")
        batch = await batches.imported(hub, guide_bundles.bundle(named))
        hub.search_index.failure = search_service.IndexRefusedError("refused")
        failed = await batches.converted(hub, batch)
        hub.search_index.failure = None

        answer = await batches.converted(hub, batch)

        [before], [after] = failed["batch"]["guides"], answer["batch"]["guides"]
        assert before["processing"]["status"] == "failed"
        assert answer["refused"] == []
        assert after["processing"]["status"] == "complete"
        assert [str(each) for each in await _guides_made_with(hub, named)] == [
            after["guideId"]
        ]

    async def test_is_finished_though_another_guide_has_its_link_now(self, hub):
        named = _named("Claims")
        other_id = await _guide_in_hub(hub, _named("Other"))
        batch = await batches.imported(hub, guide_bundles.bundle(named))
        hub.search_index.failure = search_service.IndexRefusedError("refused")
        failed = await batches.converted(hub, batch)
        hub.search_index.failure = None
        await _guide_in_hub(hub, {**named, "guideId": other_id, "versionNumber": "2.0"})

        answer = await batches.converted(hub, batch)

        [before], [after] = failed["batch"]["guides"], answer["batch"]["guides"]
        indexed, _ = hub.search_index.indexed[-1]
        assert before["processing"]["status"] == "failed"
        assert answer["refused"] == []
        assert after["processing"]["status"] == "complete"
        assert str(indexed.document_id) == after["guideId"]


class TestABatchWithTwoDocumentsForOneGuide:
    async def test_cannot_be_matched(self, hub):
        named = _named("Claims")
        guide_id = await _guide_in_hub(hub, named)
        by_id = _named("Second", guideId=guide_id)

        batch = await batches.imported(hub, guide_bundles.bundle(named, by_id))

        [problem] = batch["problems"]
        assert (problem["code"], problem["field"]) == ("duplicate_guide", "guideId")


class TestARefusedRequestToConvert:
    async def test_is_for_a_batch_that_is_not_ready(self, hub):
        file_id = await batches.claimed(hub)

        response = await hub.http.post(
            f"{batches.BATCHES}/{file_id}/conversions",
            json={"fileIds": ["file"], "convertedBy": batches.ADMIN},
        )

        assert response.status_code == 409

    async def test_names_a_file_that_is_not_in_the_batch(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))

        response = await hub.http.post(
            f"{batches.BATCHES}/{batch['fileId']}/conversions",
            json={"fileIds": ["another-file"], "convertedBy": batches.ADMIN},
        )

        assert response.status_code == 422
        assert hub.submitter.sent == []

    async def test_is_for_a_guide_whose_staged_document_expired(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))
        await hub.database[staging_store.COLLECTION_NAME].delete_one(
            {"_id": batch["guides"][0]["fileId"]}
        )

        answer = await batches.converted(hub, batch)

        assert answer["refused"][0]["reason"] == "expired"

    async def test_can_be_made_again_when_the_queue_was_out_of_reach(self, hub):
        batch = await batches.imported(hub, guide_bundles.bundle(_named("Claims")))
        hub.submitter.refusal = RuntimeError("the queue is out of reach")
        refused = await batches.converted(hub, batch)
        hub.submitter.refusal = None

        answer = await batches.converted(hub, batch)

        assert refused["refused"][0]["reason"] == "not_started"
        assert answer["refused"] == []
        assert answer["batch"]["guides"][0]["guideId"] is not None
