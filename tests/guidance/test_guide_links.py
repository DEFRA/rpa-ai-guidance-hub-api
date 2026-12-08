"""The links to SharePoint Word documents in each guide's latest version, in a real
MongoDB.

All fixture text is invented.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import uuid

import pytest

from app.guidance import guide_links, ids, models, records

FORM = (
    "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/The%20Claim%20Form.docx"
    "?d=w1&csf=1&web=1"
)
FORM_CANONICAL = (
    "https://example.sharepoint.com/teams/team1234/claims/the%20claim%20form.docx"
)
INTRODUCTION = ids.new_section_id()
CHECKS = ids.new_section_id()
SAVED = dt.datetime(2026, 11, 26, 9, 0, tzinfo=dt.UTC)

MARKDOWN = (
    "[the guide index](https://example.sharepoint.com/:w:/r/teams/Team1234/Index.docx)\n\n"
    "# Claims guide\n\n"
    "## 1 Introduction\n\n"
    f"Fill in [[**the claim form**]{{.red}}]({FORM}), then see [section 2](#2-checks).\n\n"
    "## 2 Checks\n\n"
    "- [Draft Letter](file://share.example.gov.uk/Shared/Draft%20Letter)\n"
    "- [the rules](https://www.gov.uk/rules)\n"
    "- [the claims folder](https://example.sharepoint.com/:f:/r/teams/Team1234/Claims)\n"
    f"- [the form again]({FORM})\n"
)


@pytest.fixture
async def database(mongo_database):
    """With no guide's links kept, as one case's guides are another's matches."""
    await mongo_database[guide_links.GUIDE_LINKS].delete_many({})
    await guide_links.ensure_indexes(mongo_database)
    return mongo_database


def _version(
    guide: ids.DocumentId | None = None, at: dt.datetime = SAVED
) -> models.Version:
    """A version whose sections are the two MARKDOWN has, saved `at`."""
    return models.Version(
        id=ids.new_version_id(),
        document_id=guide or ids.new_document_id(),
        content_url="s3://docs/content.md",
        created_at=at,
        sections={
            "1-introduction": models.GivenSection(INTRODUCTION),
            "2-checks": models.GivenSection(CHECKS),
        },
    )


class TestAVersionsLinks:
    async def test_are_those_to_a_named_word_document_or_a_folder_with_where_each_is(
        self, database
    ):
        version = _version()

        await guide_links.keep(database, version, MARKDOWN)

        links = await guide_links.links_of(database, version.document_id)
        assert [
            (link.position, link.section_id, link.order, link.text) for link in links
        ] == [
            (1, None, 1, "the guide index"),
            (2, INTRODUCTION, 1, "the claim form"),
            (6, CHECKS, 3, "the claims folder"),
            (7, CHECKS, 4, "the form again"),
        ]

    async def test_of_a_first_version_keep_the_section_ids_it_is_given_now(
        self, database
    ):
        """A guide's first version has no section ids until they are asked for."""
        version = dataclasses.replace(_version(), sections=None)
        await database[records.VERSIONS].insert_one(version.to_document())

        await guide_links.keep(database, version, MARKDOWN)

        kept = models.Version.from_document(
            await database[records.VERSIONS].find_one({"_id": version.id})
        )
        links = await guide_links.links_of(database, version.document_id)
        assert kept.sections is not None, "the version was given no section ids"
        assert [link.section_id for link in links] == [
            None,
            kept.sections["1-introduction"].id,
            kept.sections["2-checks"].id,
            kept.sections["2-checks"].id,
        ]

    async def test_keep_the_link_as_written_and_its_canonical_form(self, database):
        version = _version()

        await guide_links.keep(database, version, MARKDOWN)

        form = (await guide_links.links_of(database, version.document_id))[1]
        assert form.guide_id == version.document_id
        assert form.version_id == version.id
        assert form.source_link == FORM
        assert form.canonical_link == FORM_CANONICAL
        assert form.file_name == "The Claim Form.docx"

    async def test_are_recorded_once_however_often_the_version_is_kept(self, database):
        version = _version()

        await guide_links.keep(database, version, MARKDOWN)
        await guide_links.keep(database, version, MARKDOWN)

        assert len(await guide_links.links_of(database, version.document_id)) == 4

    async def test_are_none_for_a_guide_without_such_links(self, database):
        version = _version()

        await guide_links.keep(
            database,
            version,
            "## 1 Introduction\n\n[the rules](https://www.gov.uk/rules)",
        )

        assert await guide_links.links_of(database, version.document_id) == []


class TestADocumentIdLink:
    """A link to a document by its SharePoint Document ID names it for certain too,
    and is the form a source link can take."""

    async def test_is_kept_and_its_guide_found_by_its_canonical_link(self, database):
        version = _version()
        await guide_links.keep(
            database,
            version,
            "## 1 Introduction\n\n[the form by its ID](https://example.sharepoint.com/"
            "teams/Team1234/_layouts/15/DocIdRedir.aspx?ID=RPAINTRA-405-3434)",
        )

        [link] = await guide_links.links_of(database, version.document_id)
        found = await guide_links.guides_linking_to(
            database,
            "https://example.sharepoint.com/teams/team1234/_layouts/15/docidredir.aspx"
            "?id=rpaintra-405-3434",
        )

        assert (link.text, link.file_name) == ("the form by its ID", None)
        assert found == [version.document_id]


class TestAGuideSavedBeforeLinksWereKept:
    async def test_has_none(self, database):
        assert await guide_links.links_of(database, ids.new_document_id()) == []


class TestANewVersion:
    async def test_replaces_the_guides_links_with_its_own(self, database):
        first = _version()
        second = _version(first.document_id, SAVED + dt.timedelta(minutes=1))
        await guide_links.keep(database, first, MARKDOWN)

        await guide_links.keep(
            database, second, f"## 1 Introduction\n\n[the form]({FORM})"
        )

        links = await guide_links.links_of(database, first.document_id)
        assert [(link.version_id, link.text) for link in links] == [
            (second.id, "the form")
        ]

    async def test_keeps_its_links_when_an_earlier_version_is_kept_after_it(
        self, database
    ):
        """The newest by time is the guide's latest, whichever is kept last."""
        first = _version()
        second = _version(first.document_id, SAVED + dt.timedelta(minutes=1))
        await guide_links.keep(
            database, second, f"## 1 Introduction\n\n[the form]({FORM})"
        )

        await guide_links.keep(database, first, MARKDOWN)

        links = await guide_links.links_of(database, first.document_id)
        assert [(link.version_id, link.text) for link in links] == [
            (second.id, "the form")
        ]

    async def test_keeps_its_links_when_kept_at_the_same_time_as_an_earlier_one(
        self, database
    ):
        first = _version()
        second = _version(first.document_id, SAVED + dt.timedelta(minutes=1))

        await asyncio.gather(
            guide_links.keep(
                database, second, f"## 1 Introduction\n\n[the form]({FORM})"
            ),
            guide_links.keep(database, first, MARKDOWN),
        )

        links = await guide_links.links_of(database, first.document_id)
        assert [(link.version_id, link.text) for link in links] == [
            (second.id, "the form")
        ]

    async def test_leaves_other_guides_links_alone(self, database):
        other = _version()
        version = _version()
        await guide_links.keep(database, other, MARKDOWN)

        await guide_links.keep(database, version, MARKDOWN)
        await guide_links.keep(database, _version(version.document_id), "No links.")

        assert len(await guide_links.links_of(database, other.document_id)) == 4


class TestTheGuidesThatLinkToADocument:
    async def test_are_each_guide_whose_latest_version_links_to_it_once(self, database):
        twice = _version()
        once = _version()
        await guide_links.keep(database, twice, MARKDOWN)
        await guide_links.keep(
            database, once, f"## 1 Introduction\n\n[the form]({FORM})"
        )
        await guide_links.keep(database, _version(), "## 1 Introduction\n\nNo links.")

        found = await guide_links.guides_linking_to(database, FORM_CANONICAL)

        assert found == sorted([twice.document_id, once.document_id])

    async def test_are_found_through_the_index_on_the_canonical_link(self, database):
        """So the time does not grow with the number of guides."""
        await guide_links.keep(database, _version(), MARKDOWN)
        before = await _uses_of_the_canonical_link_index(database)

        await guide_links.guides_linking_to(database, FORM_CANONICAL)

        assert await _uses_of_the_canonical_link_index(database) == before + 1


async def _uses_of_the_canonical_link_index(database) -> int:
    """How many operations have used the index on each link's canonical link."""
    cursor = await database[guide_links.GUIDE_LINKS].aggregate([{"$indexStats": {}}])
    async for index in cursor:
        if index["key"] == {"links.canonicalLink": 1}:
            return index["accesses"]["ops"]
    message = "No index on links.canonicalLink"
    raise AssertionError(message)


class TestALinksWords:
    """Two links to one folder that mean one document, whatever their words' form."""

    @pytest.mark.parametrize(
        "words",
        [
            pytest.param("claim checks guide", id="in another case"),
            pytest.param(" Claim  Checks\nGuide ", id="spaced another way"),
            pytest.param("Claim Checks Guide,", id="with a comma after"),
            pytest.param("‘Claim Checks Guide’", id="in quotation marks"),
            pytest.param("Claim Checks Guide.docx", id="with the file's ending"),
            pytest.param("Claim Checks Guide.docx.", id="with the ending and a stop"),
            pytest.param(
                "Claim Checks Guide .docx", id="with a space before the ending"
            ),
            pytest.param("‘ Claim Checks Guide ’", id="spaced inside quotation marks"),
        ],
    )
    def test_are_evened_out(self, words):
        assert guide_links.evened_words(words) == guide_links.evened_words(
            "Claim Checks Guide"
        )

    @pytest.mark.parametrize(
        "dash", ["\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212"]
    )
    def test_take_any_dash_as_a_hyphen(self, dash):
        assert guide_links.evened_words(f"Claim {dash} Checks") == "claim - checks"

    @pytest.mark.parametrize(
        "words",
        [
            pytest.param("Claim Checks Guide 2", id="with a word more"),
            pytest.param("Claim - Checks Guide", id="with a dash between words"),
            pytest.param("Claim Checks.docx Guide", id="with the ending inside"),
        ],
    )
    def test_differ_where_the_words_differ(self, words):
        assert guide_links.evened_words(words) != guide_links.evened_words(
            "Claim Checks Guide"
        )


class TestGuidesKeptBeforeFoldersWere:
    """At startup, each guide whose links were kept by an earlier reading, or never
    kept, is read again from its latest version's stored content."""

    @pytest.fixture
    async def guides(self, database, mocker):
        """No guides but those a case makes, and their content as `stored` holds it
        by its address."""
        for collection in (records.DOCUMENTS, records.VERSIONS):
            await database[collection].delete_many({})
        stored: dict[str, str | None] = {}
        read = mocker.patch.object(
            guide_links.store,
            "read",
            side_effect=lambda url, **_: (
                None if stored.get(url) is None else stored[url].encode()
            ),
        )
        return stored, read

    async def test_get_their_folder_links_kept(self, database, guides):
        stored, _ = guides
        version = await _saved(database, stored, MARKDOWN)
        await guide_links.keep(database, version, MARKDOWN)
        await database[guide_links.GUIDE_LINKS].update_one(
            {"_id": version.document_id},
            {"$set": {"links": []}, "$unset": {"reading": ""}},
        )

        await guide_links.refresh_out_of_date(database, s3_client=None)

        links = await guide_links.links_of(database, version.document_id)
        assert "the claims folder" in [link.text for link in links]

    async def test_get_their_links_kept_when_none_were(self, database, guides):
        stored, _ = guides
        version = await _saved(database, stored, MARKDOWN)

        await guide_links.refresh_out_of_date(database, s3_client=None)

        links = await guide_links.links_of(database, version.document_id)
        assert [link.text for link in links] == [
            "the guide index",
            "the claim form",
            "the claims folder",
            "the form again",
        ]

    async def test_pass_over_a_guide_whose_content_is_missing(self, database, guides):
        stored, _ = guides
        missing = await _saved(database, stored, None)
        kept = await _saved(database, stored, MARKDOWN)

        await guide_links.refresh_out_of_date(database, s3_client=None)

        assert await guide_links.links_of(database, missing.document_id) == []
        assert await guide_links.links_of(database, kept.document_id) != []

    async def test_leave_a_guide_kept_by_this_reading_unread(self, database, guides):
        stored, read = guides
        version = await _saved(database, stored, MARKDOWN)
        await guide_links.keep(database, version, MARKDOWN)

        await guide_links.refresh_out_of_date(database, s3_client=None)

        read.assert_not_called()


async def _saved(database, stored, markdown: str | None) -> models.Version:
    """A guide in the hub with one version, whose stored content is `markdown`."""
    version = dataclasses.replace(
        _version(), content_url=f"s3://docs/{ids.new_version_id()}/content.md"
    )
    stored[version.content_url] = markdown
    await records.create_version(database, version)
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
    return version
