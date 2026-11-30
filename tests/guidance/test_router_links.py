"""A guide's links to documents, and where each goes now, over HTTP, against a real
MongoDB.

All fixture text is invented.
"""

from __future__ import annotations

import datetime as dt
import uuid

import httpx2
import pytest

from app.common import mongo
from app.entrypoints.fastapi import app
from app.guidance import guide_links, ids, models, records, source_links

FORM = (
    "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/The%20Claim%20Form.docx"
    "?d=w1&csf=1&web=1"
)
FORM_CANONICAL = (
    "https://example.sharepoint.com/teams/team1234/claims/the%20claim%20form.docx"
)
SAVED = dt.datetime(2026, 11, 30, 9, 0, tzinfo=dt.UTC)

# The form is the guide's second link: the first goes to a place in the guide.
MARKDOWN = (
    "# Claims guide\n\n"
    "## 1 Introduction\n\n"
    f"See [section 2](#2-checks), then fill in [the claim form]({FORM}).\n\n"
    "## 2 Checks\n\n"
    "Check the claim.\n"
)
FORM_POSITION = 2

# The form in the path form, which has the same canonical link, and another document.
FORM_BY_PATH = (
    "https://example.sharepoint.com/teams/Team1234/Claims/The%20Claim%20Form.docx"
)
RULES = "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/Rules.docx?d=w2"


@pytest.fixture(autouse=True)
async def database(mongo_database):
    """With no guides and no guide's links, as one case's guides are another's
    matches."""
    await records.ensure_indexes(mongo_database)
    await guide_links.ensure_indexes(mongo_database)
    for collection in (records.DOCUMENTS, records.VERSIONS, guide_links.GUIDE_LINKS):
        await mongo_database[collection].delete_many({})
    app.dependency_overrides[mongo.get_db] = lambda: mongo_database
    yield mongo_database
    app.dependency_overrides.pop(mongo.get_db, None)


@pytest.fixture
async def client():
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(
        transport=transport, base_url="http://test"
    ) as http_client:
        yield http_client


async def _guide(
    database,
    title: str,
    source_link: source_links.SourceLink | None = None,
    markdown: str | None = None,
) -> models.Version:
    """A guide with one version called `title`, made from `source_link`, whose links
    to documents are those of `markdown`."""
    version = await records.create_version(
        database,
        models.Version(
            id=ids.new_version_id(),
            document_id=ids.new_document_id(),
            content_url="s3://docs/content.md",
            title=title,
            created_at=SAVED,
            sections={},
            source_link=source_link,
        ),
    )
    await records.create(
        database,
        models.Document(
            id=version.document_id,
            upload_id=ids.UploadId(str(uuid.uuid4())),
            file_id=ids.FileId(str(uuid.uuid4())),
            metadata={},
            created_at=SAVED,
        ),
    )
    if markdown is not None:
        await guide_links.keep(database, version, markdown)
    return version


class TestALinkToAWordDocument:
    async def test_goes_to_the_document_when_no_guide_came_from_it(
        self, client, database
    ):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert (response.status_code, response.json()) == (
            200,
            {
                "id": f"{linking.id}.{FORM_POSITION}",
                "text": "the claim form",
                "link": FORM,
                "fileName": "The Claim Form.docx",
                "goesTo": None,
                "sameDocument": {"links": 1, "guides": 1},
            },
        )

    async def test_goes_to_the_guide_that_came_from_the_document(
        self, client, database
    ):
        form_guide = await _guide(
            database,
            "Fill in the claim form",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert (response.status_code, response.json()) == (
            200,
            {
                "id": f"{linking.id}.{FORM_POSITION}",
                "text": "the claim form",
                "link": FORM,
                "fileName": "The Claim Form.docx",
                "goesTo": {
                    "guideId": str(form_guide.document_id),
                    "title": "Fill in the claim form",
                    "because": "source-link",
                },
                "sameDocument": {"links": 1, "guides": 1},
            },
        )


class TestAChoiceForALink:
    async def test_would_change_every_link_to_the_same_document_in_every_guide(
        self, client, database
    ):
        linking = await _guide(
            database,
            "Claims guide",
            markdown=f"{MARKDOWN}\nSend [the form]({FORM}) back.\n",
        )
        await _guide(
            database,
            "Payments guide",
            markdown=f"Use [the form]({FORM_BY_PATH}) and [the rules]({RULES}).\n",
        )
        await _guide(database, "Rules guide", markdown=f"Read [the rules]({RULES}).\n")

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert response.json().get("sameDocument") == {"links": 3, "guides": 2}


class TestALinkTheGuideDoesNotHave:
    @pytest.mark.parametrize(
        "position",
        [
            pytest.param(1, id="a place in the guide"),
            pytest.param(3, id="past the last link"),
        ],
    )
    async def test_is_not_found(self, client, database, position):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        link_id = f"{linking.id}.{position}"

        response = await client.get(f"/guides/{linking.document_id}/links/{link_id}")

        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Guide {linking.document_id} has no link {link_id}"},
        )

    async def test_is_not_found_in_a_version_that_is_no_longer_the_latest(
        self, client, database
    ):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        link_id = f"{ids.new_version_id()}.{FORM_POSITION}"

        response = await client.get(f"/guides/{linking.document_id}/links/{link_id}")

        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Guide {linking.document_id} has no link {link_id}"},
        )

    @pytest.mark.parametrize(
        "link_id",
        [
            pytest.param("2", id="no version"),
            pytest.param("not-a-version.2", id="a version that is not an id"),
            pytest.param("0199b8a2-4c1f-7e21-8b4c-2f9a6d1e3b57.two", id="no number"),
        ],
    )
    async def test_is_not_found_by_an_id_of_another_form(
        self, client, database, link_id
    ):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.get(f"/guides/{linking.document_id}/links/{link_id}")

        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Guide {linking.document_id} has no link {link_id}"},
        )
