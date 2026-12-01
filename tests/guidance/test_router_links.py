"""A guide's links to documents, and where each goes now, over HTTP, against a real
MongoDB.

All fixture text is invented.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid

import httpx2
import pytest

from app.common import mongo
from app.entrypoints import fastapi
from app.guidance import (
    guide_links,
    ids,
    link_choices,
    link_targets,
    models,
    records,
    router,
    source_links,
)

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

# A folder of guides, by a view of its library and by its sharing link.
FOLDER = (
    "https://example.sharepoint.com/teams/Team1234/Claims/Forms/AllItems.aspx"
    "?id=%2Fteams%2FTeam1234%2FClaims%2FGeneral&viewid=00000000%2D0000"
)
FOLDER_SHARED = (
    "https://example.sharepoint.com/:f:/r/teams/Team1234/Claims/General?csf=1"
)
FOLDER_CANONICAL = "https://example.sharepoint.com/teams/team1234/claims/general"


@pytest.fixture(autouse=True)
async def database(mongo_database):
    """With no guides and no guide's links, as one case's guides are another's
    matches."""
    await records.ensure_indexes(mongo_database)
    await guide_links.ensure_indexes(mongo_database)
    await link_choices.ensure_indexes(mongo_database)
    for collection in (
        records.DOCUMENTS,
        records.VERSIONS,
        guide_links.GUIDE_LINKS,
        link_choices.LINK_CHOICES,
    ):
        await mongo_database[collection].delete_many({})
    fastapi.app.dependency_overrides[mongo.get_db] = lambda: mongo_database
    yield mongo_database
    fastapi.app.dependency_overrides.pop(mongo.get_db, None)


@pytest.fixture
async def client():
    transport = httpx2.ASGITransport(app=fastapi.app)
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
                "kind": "word-document",
                "text": "the claim form",
                "link": FORM,
                "fileName": "The Claim Form.docx",
                "goesTo": None,
                "matched": None,
                "reach": {"links": 1, "guides": 1},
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
                "kind": "word-document",
                "text": "the claim form",
                "link": FORM,
                "fileName": "The Claim Form.docx",
                "goesTo": {
                    "guideId": str(form_guide.document_id),
                    "title": "Fill in the claim form",
                    "because": "source-link",
                },
                "matched": {
                    "guideId": str(form_guide.document_id),
                    "title": "Fill in the claim form",
                    "because": "source-link",
                },
                "reach": {"links": 1, "guides": 1},
            },
        )

    async def test_reads_the_guide_that_came_from_the_document_once(
        self, client, database, mocker
    ):
        form_guide = await _guide(
            database,
            "Fill in the claim form",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        names = {linking.document_id: "Claims guide", form_guide.document_id: "form"}
        known_by = mocker.spy(records, "guides_known_by")
        latest = mocker.spy(records, "latest_version")

        await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert known_by.call_count == 1
        assert [names[call.args[1]] for call in latest.call_args_list] == [
            "Claims guide",
            "form",
        ]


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

        assert response.json().get("reach") == {"links": 3, "guides": 2}

    async def test_for_a_folder_link_would_change_the_links_there_with_its_words(
        self, client, database
    ):
        """A folder holds many guides: a link's words name the one it means."""
        linking = await _guide(
            database,
            "Claims guide",
            markdown=(
                f"Use the [Claim Checks Guide]({FOLDER}), "
                f"then the [Reductions Guide]({FOLDER}).\n"
            ),
        )
        await _guide(
            database,
            "Payments guide",
            markdown=f"See the [claim checks  guide.]({FOLDER_SHARED})\n",
        )

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.1"
        )

        assert (response.status_code, response.json()) == (
            200,
            {
                "id": f"{linking.id}.1",
                "kind": "folder",
                "text": "Claim Checks Guide",
                "link": FOLDER,
                "fileName": "General",
                "goesTo": None,
                "matched": None,
                "reach": {"links": 2, "guides": 2},
            },
        )

    async def test_for_a_folder_link_with_no_words_would_change_those_with_its_picture(
        self, client, database
    ):
        """A link that holds only a picture means what its picture shows."""
        checks, reductions = "../assets/0a1b2c.png", "../assets/9f8e7d.png"
        linking = await _guide(
            database,
            "Claims guide",
            markdown=f"See [![]({checks})]({FOLDER}) and [![]({reductions})]({FOLDER}).\n",
        )
        await _guide(
            database,
            "Payments guide",
            markdown=f"See [![]({checks})]({FOLDER_SHARED}).\n",
        )

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.1"
        )

        assert response.json().get("reach") == {"links": 2, "guides": 2}


class TestAGuidesLinks:
    async def test_are_those_to_documents_and_folders_by_address_and_words(
        self, client, database
    ):
        linking = await _guide(
            database,
            "Claims guide",
            markdown=f"{MARKDOWN}\nUse the [Claim Checks Guide]({FOLDER}).\n",
        )

        response = await client.get(f"/guides/{linking.document_id}/links")

        assert (response.status_code, response.json()) == (
            200,
            {
                "versionId": str(linking.id),
                "items": [
                    {
                        "id": f"{linking.id}.{FORM_POSITION}",
                        "href": FORM,
                        "kind": "word-document",
                        "text": "the claim form",
                        "picture": None,
                    },
                    {
                        "id": f"{linking.id}.3",
                        "href": FOLDER,
                        "kind": "folder",
                        "text": "Claim Checks Guide",
                        "picture": None,
                    },
                ],
            },
        )

    async def test_are_none_for_a_guide_with_no_record_of_them(self, client, database):
        guide = await _guide(database, "Claims guide")

        response = await client.get(f"/guides/{guide.document_id}/links")

        assert (response.status_code, response.json()) == (
            200,
            {"versionId": None, "items": []},
        )

    async def test_give_a_link_with_no_words_the_picture_it_holds(
        self, client, database
    ):
        """Two such links to one folder differ only by their pictures."""
        checks, reductions = "../assets/0a1b2c.png", "../assets/9f8e7d.png"
        linking = await _guide(
            database,
            "Claims guide",
            markdown=f"See [![]({checks})]({FOLDER}) and [![]({reductions})]({FOLDER}).\n",
        )

        response = await client.get(f"/guides/{linking.document_id}/links")

        assert [
            (item.get("text"), item.get("picture")) for item in response.json()["items"]
        ] == [("", checks), ("", reductions)]

    async def test_give_a_link_to_a_document_a_guide_came_from_that_guides_page(
        self, client, database
    ):
        """Its address as the guide's content gives it, so the page can find it."""
        form_guide = await _guide(
            database,
            "Fill in the claim form",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.get(f"/guides/{linking.document_id}/links")

        assert [item.get("href") for item in response.json()["items"]] == [
            f"/guides/{form_guide.document_id}?link={linking.id}.{FORM_POSITION}"
        ]

    async def test_give_two_with_the_same_words_to_one_guide_an_address_each(
        self, client, database, mocker
    ):
        """Links to two documents that versions of one guide came from both go to that
        guide; the page still tells them apart by their address and words."""
        old = "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/Old.docx?d=w3"
        new = "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/New.docx?d=w4"
        guide = await _guide(database, "The guide", source_link=_source(old))
        await records.create_version(
            database,
            dataclasses.replace(
                guide,
                id=ids.new_version_id(),
                created_at=SAVED + dt.timedelta(minutes=1),
                source_link=_source(new),
            ),
        )
        markdown = (
            f"## 1 Introduction\n\nSee [the guide]({old}) and [the guide]({new}).\n"
        )
        linking = await _guide(database, "Claims guide", markdown=markdown)
        mocker.patch.object(router.store, "read", return_value=markdown.encode())

        listed = await client.get(f"/guides/{linking.document_id}/links")
        content = await client.get(f"/guides/{linking.document_id}/content")

        addresses = [item["href"] for item in listed.json()["items"]]
        assert len(set(addresses)) == len(addresses) == 2
        assert [f"]({address})" in content.text for address in addresses] == [
            True,
            True,
        ]


def _source(link: str) -> source_links.SourceLink:
    return source_links.SourceLink(
        link, str(link_targets.target_of(link).canonical_link)
    )


class TestAMaintainersChoice:
    async def test_sends_a_link_to_its_document_to_the_guide_chosen(
        self, client, database
    ):
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await link_choices.choose(
            database, link_choices.Target(FORM_CANONICAL, None), chosen.document_id
        )

        listed = await client.get(f"/guides/{linking.document_id}/links")
        one = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert (listed.json()["items"][0]["href"], one.json().get("goesTo")) == (
            f"/guides/{chosen.document_id}?link={linking.id}.{FORM_POSITION}",
            {
                "guideId": str(chosen.document_id),
                "title": "Fill in the claim form",
                "because": "choice",
            },
        )

    async def test_sends_the_link_there_in_the_guides_content(
        self, client, database, mocker
    ):
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await link_choices.choose(
            database, link_choices.Target(FORM_CANONICAL, None), chosen.document_id
        )
        mocker.patch.object(router.store, "read", return_value=MARKDOWN.encode())

        response = await client.get(f"/guides/{linking.document_id}/content")

        assert response.text == MARKDOWN.replace(
            f"({FORM})",
            f"(/guides/{chosen.document_id}?link={linking.id}.{FORM_POSITION})",
        )

    async def test_comes_before_the_guide_that_came_from_the_document(
        self, client, database
    ):
        await _guide(
            database,
            "The form's own guide",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await link_choices.choose(
            database, link_choices.Target(FORM_CANONICAL, None), chosen.document_id
        )

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert response.json()["goesTo"]["guideId"] == str(chosen.document_id)

    async def test_of_a_guide_no_longer_in_the_hub_is_not_applied(
        self, client, database
    ):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await link_choices.choose(
            database, link_choices.Target(FORM_CANONICAL, None), ids.new_document_id()
        )

        response = await client.get(
            f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"
        )

        assert response.json()["goesTo"] is None

    async def test_for_a_folder_goes_with_the_words_it_was_made_for(
        self, client, database
    ):
        chosen = await _guide(database, "Claim checks")
        linking = await _guide(
            database,
            "Claims guide",
            markdown=(
                f"Use the [Claim Checks Guide]({FOLDER}), "
                f"then the [Reductions Guide]({FOLDER}).\n"
            ),
        )
        await link_choices.choose(
            database,
            link_choices.Target(FOLDER_CANONICAL, "claim checks guide"),
            chosen.document_id,
        )

        response = await client.get(f"/guides/{linking.document_id}/links")

        assert [item["href"] for item in response.json()["items"]] == [
            f"/guides/{chosen.document_id}?link={linking.id}.1",
            FOLDER,
        ]


def _form_of(linking: models.Version) -> str:
    """The address of the form's link in `linking`'s guide."""
    return f"/guides/{linking.document_id}/links/{linking.id}.{FORM_POSITION}"


class TestMakingAChoice:
    async def test_sends_the_link_to_the_guide_chosen_and_answers_where_it_goes(
        self, client, database
    ):
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(chosen.document_id)}
        )

        assert (response.status_code, response.json().get("goesTo")) == (
            200,
            {
                "guideId": str(chosen.document_id),
                "title": "Fill in the claim form",
                "because": "choice",
            },
        )

    async def test_again_sends_it_to_the_guide_chosen_last(self, client, database):
        first = await _guide(database, "Fill in the claim form")
        last = await _guide(database, "Fill in the new claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(first.document_id)}
        )

        response = await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(last.document_id)}
        )

        assert response.json()["goesTo"]["guideId"] == str(last.document_id)

    async def test_is_refused_for_a_link_a_guide_came_from_with_no_choice_made(
        self, client, database
    ):
        await _guide(
            database,
            "The form's own guide",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(chosen.document_id)}
        )

        assert (response.status_code, response.json()) == (
            409,
            {"detail": "A guide in the hub came from this link's document"},
        )

    async def test_is_refused_for_a_guide_not_in_the_hub(self, client, database):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        missing = ids.new_document_id()

        response = await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(missing)}
        )

        assert (response.status_code, response.json()) == (
            422,
            {"detail": f"No guide {missing}"},
        )

    @pytest.mark.parametrize(
        "body", [{}, {"guideId": "not-a-guide-id"}], ids=["missing", "malformed"]
    )
    async def test_is_refused_without_a_guide_id(self, client, database, body):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.put(f"{_form_of(linking)}/choice", json=body)

        assert (
            response.status_code,
            [error["loc"] for error in response.json()["detail"]],
        ) == (422, [["body", "guideId"]])
        assert await database[link_choices.LINK_CHOICES].count_documents({}) == 0

    async def test_is_refused_for_a_link_the_guide_does_not_have(
        self, client, database
    ):
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        link_id = f"{linking.id}.1"

        response = await client.put(
            f"/guides/{linking.document_id}/links/{link_id}/choice",
            json={"guideId": str(chosen.document_id)},
        )

        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Guide {linking.document_id} has no link {link_id}"},
        )


class TestAChoiceMadeBeforeAGuideCameFromTheDocument:
    async def test_stays_first_and_says_where_the_link_would_go_without_it(
        self, client, database
    ):
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(chosen.document_id)}
        )
        form_guide = await _guide(
            database,
            "The form's own guide",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )

        body = (await client.get(_form_of(linking))).json()

        assert (body["goesTo"]["guideId"], body["matched"]["guideId"]) == (
            str(chosen.document_id),
            str(form_guide.document_id),
        )

    async def test_can_still_be_changed(self, client, database):
        """Only a link with no choice yet keeps the guide its document came to be."""
        first = await _guide(database, "Fill in the claim form")
        last = await _guide(database, "Fill in the new claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(first.document_id)}
        )
        await _guide(
            database,
            "The form's own guide",
            source_link=source_links.SourceLink(FORM, FORM_CANONICAL),
        )

        response = await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(last.document_id)}
        )

        assert (response.status_code, response.json()["goesTo"]["guideId"]) == (
            200,
            str(last.document_id),
        )


class TestRemovingAChoice:
    async def test_sends_the_link_where_it_went_without_it(self, client, database):
        chosen = await _guide(database, "Fill in the claim form")
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await client.put(
            f"{_form_of(linking)}/choice", json={"guideId": str(chosen.document_id)}
        )

        response = await client.delete(f"{_form_of(linking)}/choice")

        assert (response.status_code, response.json().get("goesTo", "missing")) == (
            200,
            None,
        )

    async def test_not_made_is_not_found(self, client, database):
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)

        response = await client.delete(f"{_form_of(linking)}/choice")

        assert (response.status_code, response.json()) == (
            404,
            {"detail": "No guide is chosen for this link"},
        )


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

    async def test_is_not_found_while_its_guides_links_are_a_versions_before(
        self, client, database
    ):
        """A save records a new version, then its links: in between, or when keeping
        them fails, the links kept are the version before's."""
        linking = await _guide(database, "Claims guide", markdown=MARKDOWN)
        await records.create_version(
            database,
            models.Version(
                id=ids.new_version_id(),
                document_id=linking.document_id,
                content_url="s3://docs/next/content.md",
                title="Claims guide",
                created_at=SAVED + dt.timedelta(days=1),
                sections={},
            ),
        )
        link_id = f"{linking.id}.{FORM_POSITION}"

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
