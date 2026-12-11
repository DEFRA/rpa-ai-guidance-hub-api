"""Finding which SharePoint links the hub already has a guide for, and which guide,
with `scripts/known_guides.js`, run by `mongosh` in the test MongoDB's own container.

All fixture text is invented.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import uuid
from typing import Any

import pytest

from app.guidance import ids, models, records, source_links

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "known_guides.js"
SAVED = dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.UTC)


def _canonical(link: str) -> str:
    return source_links.checked(link).canonical_link


def _run(mongo_container: Any, links: list[str]) -> dict[str, str]:
    """Run the script as `add_guides.sh` does, and answer the JSON it prints last."""
    uri = (
        f"mongodb://{mongo_container.username}:{mongo_container.password}"
        "@localhost:27017/test-database?authSource=admin"
    )
    given = f"const links = {json.dumps(links)};\n"
    command = ["mongosh", uri, "--quiet", "--eval", given + SCRIPT.read_text()]
    exit_code, (out, err) = mongo_container.get_wrapped_container().exec_run(
        command, demux=True
    )
    assert (exit_code, (err or b"").decode()) == (0, "")
    return json.loads(out.decode().strip().splitlines()[-1])


async def _version_from(
    database: Any, link: str, guide_id: ids.DocumentId | None = None
) -> ids.DocumentId:
    """A version of a guide, from the document at `link`; the guide is recorded only
    when `guide_id` is not given."""
    recorded = guide_id is None
    guide_id = guide_id or ids.new_document_id()
    await records.create_version(
        database,
        models.Version(
            id=ids.new_version_id(),
            document_id=guide_id,
            content_url=f"s3://example-managed-docs/{guide_id}/content.md",
            created_at=SAVED,
            title="Claims guide",
            version_number="1.0",
            source_link=source_links.checked(link),
        ),
    )
    if recorded:
        await records.create(
            database,
            models.Document(
                id=guide_id,
                upload_id=f"upload-{guide_id}",
                file_id=f"file-{guide_id}",
                created_at=SAVED,
            ),
        )
    return guide_id


@pytest.fixture
async def database(mongo_database):
    await records.ensure_indexes(mongo_database)
    return mongo_database


class Links:
    """Links to documents in a folder of this test's own, as the test database is
    shared between tests."""

    def __init__(self) -> None:
        folder = f"https://example.sharepoint.com/:w:/r/teams/Team1234/{uuid.uuid4()}"
        self.claims = f"{folder}/Claims%20Guide.docx?d=w0001"
        self.payments = f"{folder}/Payments%20Guide.docx?d=w0002"
        self.forms = f"{folder}/Forms%20Guide.docx?d=w0003"


@pytest.fixture
def links() -> Links:
    return Links()


class TestKnownLinks:
    async def test_it_answers_each_link_a_guide_in_the_hub_came_from_with_the_guide(
        self, database, mongo_container, links
    ):
        claims = await _version_from(database, links.claims)
        payments = await _version_from(database, links.payments)

        known = _run(
            mongo_container,
            [
                _canonical(links.claims),
                _canonical(links.forms),
                _canonical(links.payments),
            ],
        )

        assert known == {
            _canonical(links.claims): str(claims),
            _canonical(links.payments): str(payments),
        }

    async def test_a_link_only_a_version_with_no_guide_came_from_is_not_known(
        self, database, mongo_container, links
    ):
        await _version_from(database, links.claims, guide_id=ids.new_document_id())

        assert _run(mongo_container, [_canonical(links.claims)]) == {}

    async def test_a_link_an_earlier_version_came_from_is_known(
        self, database, mongo_container, links
    ):
        guide_id = await _version_from(database, links.claims)
        await _version_from(database, links.payments, guide_id=guide_id)

        assert _run(mongo_container, [_canonical(links.claims)]) == {
            _canonical(links.claims): str(guide_id)
        }
