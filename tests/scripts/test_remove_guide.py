"""Removing a guide, and everything that refers to it, with `scripts/remove_guide.js`,
run by `mongosh` in the test MongoDB's own container, as the CDP Terminal runs it.

All fixture text is invented.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Any

import pytest

from app.guidance import guide_links, ids, link_choices, models, records
from app.guidance.documents.staging import store as staging_store
from app.users import ids as users_ids
from app.users import models as users_models
from app.users import records as users_records

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "remove_guide.js"
SAVED = dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.UTC)
BUCKET = "example-managed-docs"
FORM = (
    "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/The%20Claim%20Form.docx"
)
FOLDER = "https://example.sharepoint.com/:f:/r/teams/Team1234/Claims"


def _run(
    mongo_container: Any,
    guide_id: ids.DocumentId,
    mode: str,
    planned: list[ids.VersionId] | None = None,
) -> dict[str, Any]:
    """Run the script as `mongosh "$MONGO_URI" --eval '…' --file remove_guide.js`
    does, and answer the JSON it prints last."""
    uri = (
        f"mongodb://{mongo_container.username}:{mongo_container.password}"
        "@localhost:27017/test-database?authSource=admin"
    )
    given = f'const guideId = "{guide_id}", mode = "{mode}"'
    if planned is not None:
        given += f", planned = {json.dumps([str(version) for version in planned])}"
    given += ";\n"
    command = ["mongosh", uri, "--quiet", "--eval", given + SCRIPT.read_text()]
    exit_code, (out, err) = mongo_container.get_wrapped_container().exec_run(
        command, demux=True
    )
    assert (exit_code, (err or b"").decode()) == (0, "")
    return json.loads(out.decode().strip().splitlines()[-1])


async def _guide(
    database: Any, title: str
) -> tuple[ids.DocumentId, list[ids.VersionId]]:
    """A guide with two versions, the later one titled `title` and linking to a Word
    document and a folder."""
    guide_id = ids.new_document_id()
    versions = []
    for number, named, at in (
        ("1.0", "First draft", SAVED),
        ("2.0", title, SAVED + dt.timedelta(days=1)),
    ):
        version = models.Version(
            id=ids.new_version_id(),
            document_id=guide_id,
            content_url=f"s3://{BUCKET}/{guide_id}/{ids.new_version_id()}/content.md",
            created_at=at,
            title=named,
            version_number=number,
        )
        await records.create_version(database, version)
        versions.append(version.id)
    await guide_links.keep(
        database,
        version,
        f"# {title}\n\nSee [the form]({FORM}) in [the folder]({FOLDER}).\n",
    )
    await records.create(
        database,
        models.Document(
            id=guide_id,
            upload_id=f"upload-{guide_id}",
            file_id=f"file-{guide_id}",
            created_at=SAVED,
        ),
    )
    return guide_id, versions


async def _user(database: Any, *guides: ids.DocumentId) -> users_ids.UserId:
    """A user who has pinned, bookmarked to a case and opened each of `guides`."""
    user = users_models.User(
        id=users_ids.new_user_id(),
        tenant_id="tenant",
        object_id=str(users_ids.new_user_id()),
        display_name="Example User",
        created_at=SAVED,
        pins=tuple(users_models.Pin(document_id=guide) for guide in guides),
        recently_opened=tuple(
            users_models.Opened(document_id=guide, opened_at=SAVED) for guide in guides
        ),
        cases=(
            users_models.Case(
                key=users_ids.new_case_key(),
                type="case",
                ref="CASE-0001",
                bookmarks=tuple(
                    users_models.Bookmark(
                        document_id=guide,
                        section_id=ids.new_section_id(),
                        heading="1 Introduction",
                        created_at=SAVED,
                    )
                    for guide in guides
                ),
            ),
        ),
    )
    await database[users_records.USERS].insert_one(user.to_document())
    return user.id


def _guides_in(user: users_models.User | None) -> dict[str, list[ids.DocumentId]]:
    assert user is not None
    return {
        "pins": [pin.document_id for pin in user.pins],
        "bookmarks": [
            bookmark.document_id for case in user.cases for bookmark in case.bookmarks
        ],
        "recentlyOpened": [opened.document_id for opened in user.recently_opened],
    }


def _choice_for(target: str) -> link_choices.Target:
    return link_choices.Target(canonical_link=target, meaning=None)


@pytest.fixture
async def database(mongo_database):
    await records.ensure_indexes(mongo_database)
    await guide_links.ensure_indexes(mongo_database)
    return mongo_database


class TestPlan:
    async def test_it_names_the_guide_its_versions_and_folder_and_counts_what_refers_to_it(
        self, database, mongo_container
    ):
        guide_id, versions = await _guide(database, "Claims guide")
        await link_choices.choose(
            database, _choice_for("https://example.com/a"), guide_id
        )
        await _user(database, guide_id)

        plan = _run(mongo_container, guide_id, "plan")

        assert plan == {
            "found": True,
            "guideId": str(guide_id),
            "title": "Claims guide",
            "versionIds": sorted(str(version) for version in versions),
            "folders": [f"s3://{BUCKET}/{guide_id}/"],
            "counts": {
                "versions": 2,
                "guideLinks": 1,
                "linkChoices": 1,
                "staging": 0,
                "pins": 1,
                "bookmarks": 1,
                "recentlyOpened": 1,
            },
        }

    async def test_it_removes_nothing(self, database, mongo_container):
        guide_id, _ = await _guide(database, "Claims guide")

        _run(mongo_container, guide_id, "plan")

        assert await records.find(database, guide_id) is not None

    async def test_a_guide_the_hub_does_not_have_is_not_found(self, mongo_container):
        guide_id = ids.new_document_id()

        plan = _run(mongo_container, guide_id, "plan")

        assert plan == {"found": False, "guideId": str(guide_id)}


class TestRemove:
    async def test_the_guide_its_versions_and_its_links_are_removed(
        self, database, mongo_container
    ):
        guide_id, _ = await _guide(database, "Claims guide")

        _run(mongo_container, guide_id, "remove")

        assert (
            await records.find(database, guide_id),
            await records.versions_of(database, guide_id),
            await guide_links.links_of(database, guide_id),
        ) == (None, [], [])

    async def test_each_choice_that_sends_links_to_the_guide_is_removed(
        self, database, mongo_container
    ):
        guide_id, _ = await _guide(database, "Claims guide")
        other_id, _ = await _guide(database, "Payments guide")
        to_guide = _choice_for("https://example.com/to-guide")
        to_other = _choice_for("https://example.com/to-other")
        await link_choices.choose(database, to_guide, guide_id)
        await link_choices.choose(database, to_other, other_id)

        _run(mongo_container, guide_id, "remove")

        assert list(await link_choices.of(database, [to_guide, to_other])) == [to_other]

    async def test_each_users_pins_bookmarks_and_openings_of_the_guide_are_removed(
        self, database, mongo_container
    ):
        guide_id, _ = await _guide(database, "Claims guide")
        other_id, _ = await _guide(database, "Payments guide")
        user_id = await _user(database, guide_id, other_id)

        _run(mongo_container, guide_id, "remove")

        user = await users_records.find(database, user_id)
        assert _guides_in(user) == {
            "pins": [other_id],
            "bookmarks": [other_id],
            "recentlyOpened": [other_id],
        }

    async def test_another_guide_is_kept(self, database, mongo_container):
        guide_id, _ = await _guide(database, "Claims guide")
        other_id, other_versions = await _guide(database, "Payments guide")

        _run(mongo_container, guide_id, "remove")

        kept = await records.versions_of(database, other_id)
        assert sorted(version.id for version in kept) == sorted(other_versions)

    async def test_it_reports_what_it_removed(self, database, mongo_container):
        guide_id, _ = await _guide(database, "Claims guide")
        await link_choices.choose(
            database, _choice_for("https://example.com/b"), guide_id
        )
        await _user(database, guide_id)
        await _user(database, guide_id)

        report = _run(mongo_container, guide_id, "remove")

        assert report == {
            "found": True,
            "guideId": str(guide_id),
            "removed": {
                "versions": 2,
                "guideLinks": 1,
                "linkChoices": 1,
                "staging": 0,
                "pins": 2,
                "bookmarks": 2,
                "recentlyOpened": 2,
                "guides": 1,
            },
        }

    async def test_its_staging_records_are_removed(self, database, mongo_container):
        guide_id, _ = await _guide(database, "Claims guide")
        other_id, _ = await _guide(database, "Payments guide")
        for staged_for in (guide_id, other_id):
            await database[staging_store.COLLECTION_NAME].insert_one(
                {"_id": f"file-{staged_for}", "document_id": staged_for}
            )

        _run(mongo_container, guide_id, "remove")

        kept = await database[staging_store.COLLECTION_NAME].distinct(
            "document_id", {"document_id": {"$in": [guide_id, other_id]}}
        )
        assert kept == [other_id]

    async def test_a_guide_with_a_version_saved_since_the_plan_removes_nothing(
        self, database, mongo_container
    ):
        guide_id, versions = await _guide(database, "Claims guide")

        report = _run(mongo_container, guide_id, "remove", planned=versions[:1])

        assert report == {"found": True, "guideId": str(guide_id), "changed": True}
        assert await records.find(database, guide_id) is not None

    async def test_a_guide_as_planned_is_removed(self, database, mongo_container):
        guide_id, versions = await _guide(database, "Claims guide")

        _run(mongo_container, guide_id, "remove", planned=versions)

        assert await records.find(database, guide_id) is None

    async def test_a_guide_the_hub_does_not_have_removes_nothing(
        self, database, mongo_container
    ):
        guide_id = ids.new_document_id()
        user_id = await _user(database, guide_id)

        report = _run(mongo_container, guide_id, "remove")

        user = await users_records.find(database, user_id)
        assert (report, _guides_in(user)) == (
            {"found": False, "guideId": str(guide_id)},
            {"pins": [guide_id], "bookmarks": [guide_id], "recentlyOpened": [guide_id]},
        )
