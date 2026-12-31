"""Recording documents and versions in a real MongoDB (testcontainers).

What these are for is the one thing the router's stand-in collections cannot show
faithfully: which clashes Mongo reports, and which of them is an earlier attempt's
work to keep rather than a fault to raise.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid

import pymongo.errors
import pytest

from app.guidance import ids, models, records, source_links


@pytest.fixture
async def database(mongo_database):
    await records.ensure_indexes(mongo_database)
    return mongo_database


def _document(
    document_id: str, upload_id: str, metadata: dict[str, str] | None = None
) -> models.Document:
    return models.Document(
        id=document_id,
        upload_id=upload_id,
        file_id=str(uuid.uuid4()),
        metadata=metadata or {},
        created_at=dt.datetime.now(tz=dt.UTC),
    )


def _version(version_id: str, document_id: str, content_url: str) -> models.Version:
    return models.Version(
        id=version_id,
        document_id=document_id,
        content_url=content_url,
        created_at=dt.datetime.now(tz=dt.UTC),
    )


class TestCreatingADocument:
    async def test_a_document_already_recorded_is_answered_as_it_stands(self, database):
        document_id, upload_id = str(uuid.uuid4()), str(uuid.uuid4())
        first = await records.create(
            database, _document(document_id, upload_id, {"title": "first"})
        )

        again = await records.create(
            database, _document(document_id, upload_id, {"title": "again"})
        )

        assert again.metadata == {"title": "first"}
        assert again.id == first.id
        assert (
            await database[records.DOCUMENTS].count_documents({"_id": document_id}) == 1
        )

    async def test_an_upload_already_made_into_another_document_is_raised(
        self, database
    ):
        """A clash on the upload, not on the id: there is no record under this id to
        answer, so it is not an earlier attempt at this document."""
        upload_id = str(uuid.uuid4())
        await records.create(database, _document(str(uuid.uuid4()), upload_id))
        another = _document(str(uuid.uuid4()), upload_id)

        with pytest.raises(pymongo.errors.DuplicateKeyError):
            await records.create(database, another)


class TestCreatingAVersion:
    async def test_a_version_already_recorded_is_answered_as_it_stands(self, database):
        document_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
        await records.create_version(
            database, _version(version_id, document_id, "s3://d/first")
        )

        again = await records.create_version(
            database, _version(version_id, document_id, "s3://d/again")
        )

        assert again.content_url == "s3://d/first"
        assert (
            await database[records.VERSIONS].count_documents({"_id": version_id}) == 1
        )

    async def test_a_version_id_taken_by_another_document_is_raised(self, database):
        version_id = str(uuid.uuid4())
        await records.create_version(
            database, _version(version_id, str(uuid.uuid4()), "s3://d/x")
        )
        misfiled = _version(version_id, str(uuid.uuid4()), "s3://d/y")

        with pytest.raises(records.MisfiledVersionError):
            await records.create_version(database, misfiled)

    async def test_a_second_version_following_the_same_one_is_refused(self, database):
        """Each was matched with the version it follows, so the second to be written
        would carry the ids of a version that is no longer the latest."""
        document_id, first = str(uuid.uuid4()), str(uuid.uuid4())
        await records.create_version(database, _version(first, document_id, "s3://d/1"))
        await records.create_version(
            database,
            dataclasses.replace(
                _version(str(uuid.uuid4()), document_id, "s3://d/2"), follows=first
            ),
        )
        overtaken = dataclasses.replace(
            _version(str(uuid.uuid4()), document_id, "s3://d/3"), follows=first
        )

        with pytest.raises(records.OvertakenVersionError):
            await records.create_version(database, overtaken)


class TestHowIdsAreStored:
    """As native uuids, which is what the models hold: an id becomes text only as an
    S3 prefix or on the wire."""

    async def test_a_documents_id_is_stored_as_a_uuid(self, database):
        document_id = ids.new_document_id()
        await records.create(database, _document(document_id, str(uuid.uuid4())))

        raw = await database[records.DOCUMENTS].find_one({"_id": document_id})

        assert isinstance(raw["_id"], uuid.UUID)

    async def test_a_versions_id_and_its_documents_are_stored_as_uuids(self, database):
        version_id, document_id = ids.new_version_id(), ids.new_document_id()
        await records.create_version(
            database, _version(version_id, document_id, "s3://d/x")
        )

        raw = await database[records.VERSIONS].find_one({"_id": version_id})

        assert isinstance(raw["_id"], uuid.UUID)
        assert isinstance(raw[records.DOCUMENT_ID], uuid.UUID)

    async def test_a_document_is_found_by_its_uuid_with_its_versions(self, database):
        document_id, version_id = ids.new_document_id(), ids.new_version_id()
        await records.create_version(
            database, _version(version_id, document_id, "s3://d/x")
        )
        await records.create(database, _document(document_id, str(uuid.uuid4())))

        found = await records.find(database, document_id)
        versions = await records.versions_of(database, document_id)

        assert found is not None
        assert found.id == document_id
        assert [version.id for version in versions] == [version_id]


class TestListingDocuments:
    async def test_documents_come_newest_first_after_the_cursor(self, database):
        await database[records.DOCUMENTS].delete_many({})
        first, second, third = (ids.new_document_id() for _ in range(3))
        for document_id in (first, second, third):
            await records.create(database, _document(document_id, str(uuid.uuid4())))

        everything = await records.list_documents(
            database, metadata={}, after=None, limit=10
        )
        older = await records.list_documents(
            database, metadata={}, after=second, limit=10
        )

        assert [d.id for d in everything] == [third, second, first]
        assert [d.id for d in older] == [first]

    async def test_a_limit_caps_the_documents_returned(self, database):
        await database[records.DOCUMENTS].delete_many({})
        for _ in range(3):
            await records.create(
                database, _document(ids.new_document_id(), str(uuid.uuid4()))
            )

        found = await records.list_documents(database, metadata={}, after=None, limit=2)

        assert len(found) == 2

    async def test_a_document_matches_when_any_value_of_a_key_is_asked_for(
        self, database
    ):
        await database[records.DOCUMENTS].delete_many({})
        both, other = ids.new_document_id(), ids.new_document_id()
        await records.create(
            database, _document(both, str(uuid.uuid4()), {"schemes": ["a", "b"]})
        )
        await records.create(
            database, _document(other, str(uuid.uuid4()), {"schemes": ["c"]})
        )

        found = await records.list_documents(
            database, metadata={"schemes": ["b", "z"]}, after=None, limit=10
        )

        assert [d.id for d in found] == [both]

    async def test_a_document_must_match_every_key_asked_for(self, database):
        await database[records.DOCUMENTS].delete_many({})
        wanted, wrong_system = ids.new_document_id(), ids.new_document_id()
        await records.create(
            database,
            _document(wanted, str(uuid.uuid4()), {"schemes": ["a"], "systems": ["x"]}),
        )
        await records.create(
            database,
            _document(
                wrong_system, str(uuid.uuid4()), {"schemes": ["a"], "systems": ["y"]}
            ),
        )

        found = await records.list_documents(
            database,
            metadata={"schemes": ["a"], "systems": ["x"]},
            after=None,
            limit=10,
        )

        assert [d.id for d in found] == [wanted]


class TestAGuidesDetailsAreItsLatestVersions:
    """Each version keeps the details given with it. A guide's details are its latest
    version's, or the guide's own where that version kept none (one saved before
    versions kept their own)."""

    @staticmethod
    async def _guide(database, own: dict, *given: dict | None) -> ids.DocumentId:
        """A guide recorded with `own` details, with a version for each of `given`,
        oldest first, each saved as a save saves one."""
        document_id = ids.new_document_id()
        await records.create(database, _document(document_id, str(uuid.uuid4()), own))
        start = dt.datetime.now(tz=dt.UTC)
        for n, details in enumerate(given):
            await records.create_version(
                database,
                models.Version(
                    id=ids.new_version_id(),
                    document_id=document_id,
                    content_url=f"s3://d/{n}",
                    created_at=start + dt.timedelta(seconds=n),
                    metadata=details,
                ),
            )
        await records.refresh_current(database, document_id)
        return document_id

    async def test_a_guide_is_found_with_its_latest_versions_details(self, database):
        guide = await self._guide(
            database, {"owner": "first"}, {"owner": "first"}, {"owner": "second"}
        )

        found = await records.find(database, guide)

        assert found.metadata == {"owner": "second"}

    async def test_a_guide_whose_latest_version_kept_none_is_found_with_its_own(
        self, database
    ):
        guide = await self._guide(database, {"owner": "first"}, None)

        found = await records.find(database, guide)

        assert found.metadata == {"owner": "first"}

    async def test_a_guide_is_listed_and_filtered_by_its_latest_versions_details(
        self, database
    ):
        old, new = f"old {uuid.uuid4()}", f"new {uuid.uuid4()}"
        guide = await self._guide(
            database, {"schemes": [old]}, {"schemes": [old]}, {"schemes": [new]}
        )

        by_new = await records.list_documents(
            database, metadata={"schemes": [new]}, after=None, limit=10
        )
        by_old = await records.list_documents(
            database, metadata={"schemes": [old]}, after=None, limit=10
        )

        assert [d.id for d in by_new] == [guide]
        assert by_new[0].metadata == {"schemes": [new]}
        assert by_old == []

    async def test_a_guide_is_counted_by_its_latest_versions_details(self, database):
        guide = await self._guide(
            database, {"schemes": ["a"]}, {"schemes": ["a"]}, {"schemes": ["b"]}
        )

        counted = await records.count_values(
            database, metadata={}, keys=["schemes"], only=[guide]
        )

        assert counted == {"schemes": {"b": 1}}

    async def test_a_pinned_guide_matches_and_reads_by_its_latest_versions_details(
        self, database
    ):
        guide = await self._guide(
            database, {"audience": ["a"]}, {"audience": ["a"]}, {"audience": ["b"]}
        )

        shown = await records.matching(database, [guide], {"audience": ["b"]})
        found = await records.find_many(database, [guide])

        assert shown == {guide}
        assert found[guide].metadata == {"audience": ["b"]}


def _as_stored(when: dt.datetime) -> dt.datetime:
    """`when` as Mongo gives it back: to the millisecond, with no zone."""
    return when.replace(microsecond=when.microsecond // 1000 * 1000, tzinfo=None)


def _made_at(
    document_id: ids.DocumentId,
    when: dt.datetime,
    details: dict | None = None,
) -> models.Version:
    return models.Version(
        id=ids.new_version_id(),
        document_id=document_id,
        content_url=f"s3://d/{uuid.uuid4()}",
        created_at=when,
        metadata=details,
    )


async def _now_of(database, document_id: ids.DocumentId) -> dict:
    """What the record of `document_id` keeps of it now."""
    found = await database[records.DOCUMENTS].find_one({"_id": document_id})
    return found[models.CURRENT]


class TestWhatAGuideIsNow:
    """A document's record keeps what the guide is now: its latest version's details
    and when it last changed, read as a list reads them."""

    async def test_a_document_is_recorded_with_its_latest_versions_details(
        self, database
    ):
        document_id = ids.new_document_id()
        start = dt.datetime.now(tz=dt.UTC)
        await records.create_version(
            database, _made_at(document_id, start, {"schemes": ["a"]})
        )
        latest = _made_at(
            document_id,
            start + dt.timedelta(seconds=1),
            {"schemes": ["b", models.NOT_SCHEME_SPECIFIC], "owner": "o"},
        )
        await records.create_version(database, latest)

        await records.create(database, _document(document_id, str(uuid.uuid4())))

        assert await _now_of(database, document_id) == {
            "metadata": {"schemes": ["b"], "owner": "o"},
            models.UPDATED_AT: _as_stored(latest.created_at),
            models.CURRENT_VERSION_ID: latest.id,
        }

    async def test_a_document_with_no_version_is_what_it_was_recorded_as(
        self, database
    ):
        document_id = ids.new_document_id()
        document = _document(document_id, str(uuid.uuid4()), {"owner": "own"})

        await records.create(database, document)

        assert await _now_of(database, document_id) == {
            "metadata": {"owner": "own"},
            models.UPDATED_AT: _as_stored(document.created_at),
            models.CURRENT_VERSION_ID: None,
        }

    async def test_a_later_version_is_made_what_the_guide_is_now(self, database):
        document_id = ids.new_document_id()
        start = dt.datetime.now(tz=dt.UTC)
        await records.create_version(
            database, _made_at(document_id, start, {"owner": "first"})
        )
        await records.create(database, _document(document_id, str(uuid.uuid4())))
        later = _made_at(
            document_id, start + dt.timedelta(seconds=1), {"owner": "second"}
        )
        await records.create_version(database, later)

        await records.refresh_current(database, document_id)

        now = await _now_of(database, document_id)
        assert now["metadata"] == {"owner": "second"}
        assert now[models.CURRENT_VERSION_ID] == later.id

    async def test_what_is_kept_of_a_later_version_is_not_taken_back(self, database):
        """As when a slower save of an earlier version refreshes after a later one."""
        document_id = ids.new_document_id()
        start = dt.datetime.now(tz=dt.UTC)
        await records.create_version(
            database, _made_at(document_id, start, {"owner": "first"})
        )
        await records.create(database, _document(document_id, str(uuid.uuid4())))
        later = {
            "metadata": {"owner": "later"},
            models.UPDATED_AT: _as_stored(start + dt.timedelta(hours=1)),
            models.CURRENT_VERSION_ID: ids.new_version_id(),
        }
        await database[records.DOCUMENTS].update_one(
            {"_id": document_id}, {"$set": {models.CURRENT: later}}
        )

        await records.refresh_current(database, document_id)

        assert await _now_of(database, document_id) == later

    async def test_a_document_that_is_not_there_is_left_alone(self, database):
        document_id = ids.new_document_id()

        await records.refresh_current(database, document_id)

        assert await records.find(database, document_id) is None


class TestRefreshingEveryCurrent:
    """Documents recorded before documents kept what they are now are given it, and
    those a server running the code before saved a version of are brought up to
    date."""

    @staticmethod
    async def _recorded_before(
        database, own: dict | None, *given: dict | None
    ) -> ids.DocumentId:
        """A document recorded as one was before, with `own` details and a version
        for each of `given`, oldest first."""
        document_id = ids.new_document_id()
        start = dt.datetime.now(tz=dt.UTC)
        for n, details in enumerate(given):
            await records.create_version(
                database,
                _made_at(document_id, start + dt.timedelta(seconds=n), details),
            )
        await database[records.DOCUMENTS].insert_one(
            _document(document_id, str(uuid.uuid4()), own).to_document()
        )
        return document_id

    async def test_each_is_given_its_latest_versions_details(self, database):
        guide = await self._recorded_before(
            database, None, {"owner": "first"}, {"owner": "second"}
        )

        await records.refresh_every_current(database)

        assert (await _now_of(database, guide))["metadata"] == {"owner": "second"}

    async def test_one_whose_latest_version_kept_none_is_given_its_own(self, database):
        guide = await self._recorded_before(database, {"owner": "own"}, None)

        await records.refresh_every_current(database)

        assert (await _now_of(database, guide))["metadata"] == {"owner": "own"}

    async def test_one_with_no_version_is_given_when_it_was_recorded(self, database):
        guide = await self._recorded_before(database, {"owner": "own"})
        recorded = await database[records.DOCUMENTS].find_one({"_id": guide})

        await records.refresh_every_current(database)

        now = await _now_of(database, guide)
        assert now[models.UPDATED_AT] == recorded["createdAt"]
        assert now[models.CURRENT_VERSION_ID] is None

    async def test_one_saved_by_a_server_running_the_code_before_is_brought_up_to_date(
        self, database
    ):
        document_id = ids.new_document_id()
        start = dt.datetime.now(tz=dt.UTC)
        await records.create_version(
            database, _made_at(document_id, start, {"owner": "first"})
        )
        await records.create(database, _document(document_id, str(uuid.uuid4())))
        # Saved without refreshing what the document keeps of it now.
        later = _made_at(
            document_id, start + dt.timedelta(seconds=1), {"owner": "second"}
        )
        await records.create_version(database, later)

        await records.refresh_every_current(database)

        now = await _now_of(database, document_id)
        assert now["metadata"] == {"owner": "second"}
        assert now[models.CURRENT_VERSION_ID] == later.id

    async def test_giving_them_again_changes_nothing(self, database):
        guide = await self._recorded_before(database, None, {"owner": "first"})
        await records.refresh_every_current(database)
        given = await _now_of(database, guide)

        await records.refresh_every_current(database)

        assert await _now_of(database, guide) == given

    async def test_what_each_is_given_is_what_the_list_works_out(self, database):
        """Each guide's details, and the order guides are listed in, are what the
        list works out from their versions."""
        await database[records.DOCUMENTS].delete_many({})
        guides = [
            await self._recorded_before(database, {"schemes": ["own"]}),
            await self._recorded_before(database, {"schemes": ["own"]}, None),
            await self._recorded_before(
                database, None, {"schemes": ["a"]}, {"schemes": ["b"]}
            ),
            await self._recorded_before(
                database, None, {"schemes": [models.NOT_SCHEME_SPECIFIC]}
            ),
            await self._recorded_before(database, None, {"systems": ["x"]}),
        ]

        await records.refresh_every_current(database)

        listed = await records.list_documents(
            database, metadata={}, after=None, limit=len(guides)
        )
        now = {guide: await _now_of(database, guide) for guide in guides}
        assert {d.id: d.metadata for d in listed} == {
            guide: now[guide].get("metadata") for guide in guides
        }
        assert [d.id for d in listed] == sorted(
            guides,
            key=lambda guide: (now[guide][models.UPDATED_AT], guide),
            reverse=True,
        )


class TestLatestVersions:
    async def test_each_document_gets_its_newest_version_and_none_without(
        self, database
    ):
        with_two, with_none = ids.new_document_id(), ids.new_document_id()
        old = _version(ids.new_version_id(), with_two, "s3://d/old")
        new = models.Version(
            id=ids.new_version_id(),
            document_id=with_two,
            content_url="s3://d/new",
            created_at=old.created_at + dt.timedelta(seconds=1),
        )
        await records.create_version(database, old)
        await records.create_version(database, new)

        latest = await records.latest_versions_of(database, [with_two, with_none])

        assert {k: v.id for k, v in latest.items()} == {with_two: new.id}


class TestEveryLatestVersion:
    @pytest.fixture(autouse=True)
    async def nothing_recorded(self, database):
        """The database is shared by the session, and this asks for all of it."""
        await database[records.DOCUMENTS].delete_many({})
        await database[records.VERSIONS].delete_many({})

    async def test_each_document_with_a_version_is_given_with_its_newest(
        self, database
    ):
        with_two, with_one, with_none = (ids.new_document_id() for _ in range(3))
        for document_id in (with_two, with_one, with_none):
            await records.create(
                database,
                _document(document_id, str(uuid.uuid4()), {"title": str(document_id)}),
            )
        old = _version(ids.new_version_id(), with_two, "s3://d/old")
        new = dataclasses.replace(
            old,
            id=ids.new_version_id(),
            content_url="s3://d/new",
            created_at=old.created_at + dt.timedelta(seconds=1),
        )
        only = _version(ids.new_version_id(), with_one, "s3://d/only")
        for version in (old, new, only):
            await records.create_version(database, version)

        every = await records.every_latest_version(database)

        assert {document.id: version.id for document, version in every} == {
            with_two: new.id,
            with_one: only.id,
        }

    async def test_a_document_is_as_recorded_not_as_its_latest_version_has_it(
        self, database
    ):
        document_id = ids.new_document_id()
        await records.create(
            database, _document(document_id, str(uuid.uuid4()), {"title": "recorded"})
        )
        await records.create_version(
            database,
            dataclasses.replace(
                _version(ids.new_version_id(), document_id, "s3://d/v"),
                metadata={"title": "of the version"},
            ),
        )

        [(document, _version_found)] = await records.every_latest_version(database)

        assert document.metadata == {"title": "recorded"}

    async def test_there_are_none_when_there_are_no_documents(self, database):
        assert await records.every_latest_version(database) == []


class TestIndexes:
    async def test_filterable_metadata_is_indexed(self, database):
        indexes = await database[records.DOCUMENTS].index_information()

        keys = {name for index in indexes.values() for name, _ in index["key"]}

        assert {f"metadata.{key}" for key in models.FILTERABLE_METADATA} <= keys


SAVED = dt.datetime(2026, 11, 27, 9, 0, tzinfo=dt.UTC)


def _canonical() -> str:
    """A canonical link to a Word document of its own, so that no other case's
    versions name it."""
    return f"https://example.sharepoint.com/teams/team1234/claims/{uuid.uuid4()}.docx"


async def _saved(
    database,
    guide: ids.DocumentId,
    minutes: int,
    canonical: str | None,
    *,
    committed: bool = True,
) -> None:
    """A version of `guide` saved `minutes` after SAVED, from `canonical`, or from no
    source link; then the guide's record, unless the save stopped before it."""
    await records.create_version(
        database,
        models.Version(
            id=ids.new_version_id(),
            document_id=guide,
            content_url="s3://docs/content.md",
            created_at=SAVED + dt.timedelta(minutes=minutes),
            source_link=(
                None
                if canonical is None
                else source_links.SourceLink(f"{canonical}?d=w1&web=1", canonical)
            ),
        ),
    )
    if committed:
        await records.create(database, _document(guide, str(uuid.uuid4())))


class TestGuidesKnownBySourceLinks:
    async def test_a_guide_is_known_by_its_latest_versions_source_link(self, database):
        guide, form = ids.new_document_id(), _canonical()
        await _saved(database, guide, 0, form)

        known = await records.guides_known_by(database, [form, _canonical()])

        assert known == {form: guide}

    async def test_a_guide_is_known_by_an_earlier_versions_source_link_too(
        self, database
    ):
        guide, before, after = ids.new_document_id(), _canonical(), _canonical()
        await _saved(database, guide, 0, before)
        await _saved(database, guide, 1, after)

        known = await records.guides_known_by(database, [before, after])

        assert known == {before: guide, after: guide}

    async def test_a_guide_is_known_by_an_earlier_source_link_when_its_latest_has_none(
        self, database
    ):
        guide, form = ids.new_document_id(), _canonical()
        await _saved(database, guide, 0, form)
        await _saved(database, guide, 1, None)

        known = await records.guides_known_by(database, [form])

        assert known == {form: guide}

    async def test_a_link_names_the_guide_whose_latest_version_has_it(self, database):
        holds_it_now, held_it_later, form = (
            ids.new_document_id(),
            ids.new_document_id(),
            _canonical(),
        )
        await _saved(database, holds_it_now, 0, form)
        await _saved(database, held_it_later, 1, form)
        await _saved(database, held_it_later, 2, _canonical())

        known = await records.guides_known_by(database, [form])

        assert known == {form: holds_it_now}

    async def test_a_link_two_latest_versions_have_names_the_newer_ones_guide(
        self, database
    ):
        older, newer, form = ids.new_document_id(), ids.new_document_id(), _canonical()
        await _saved(database, newer, 1, form)
        await _saved(database, older, 0, form)

        known = await records.guides_known_by(database, [form])

        assert known == {form: newer}

    async def test_a_link_no_latest_version_has_names_the_guide_that_held_it_last(
        self, database
    ):
        held_it_first, held_it_last, form = (
            ids.new_document_id(),
            ids.new_document_id(),
            _canonical(),
        )
        await _saved(database, held_it_first, 0, form)
        await _saved(database, held_it_last, 1, form)
        await _saved(database, held_it_first, 2, _canonical())
        await _saved(database, held_it_last, 3, None)

        known = await records.guides_known_by(database, [form])

        assert known == {form: held_it_last}

    async def test_a_version_whose_guide_was_never_recorded_names_no_guide(
        self, database
    ):
        form = _canonical()
        await _saved(database, ids.new_document_id(), 0, form, committed=False)

        known = await records.guides_known_by(database, [form])

        assert known == {}

    async def test_a_version_whose_guide_was_never_recorded_takes_no_link_from_a_guide(
        self, database
    ):
        guide, form = ids.new_document_id(), _canonical()
        await _saved(database, guide, 0, form)
        await _saved(database, ids.new_document_id(), 1, form, committed=False)

        known = await records.guides_known_by(database, [form])

        assert known == {form: guide}

    async def test_names_no_guide_for_no_links(self, database):
        assert await records.guides_known_by(database, []) == {}

    async def test_are_found_through_the_index_on_the_canonical_source_link(
        self, database
    ):
        form = _canonical()
        await _saved(database, ids.new_document_id(), 0, form)
        before = await _uses_of_the_source_link_index(database)

        await records.guides_known_by(database, [form])

        assert await _uses_of_the_source_link_index(database) > before


async def _uses_of_the_source_link_index(database) -> int:
    """How many operations have used the index on each version's canonical source
    link."""
    cursor = await database[records.VERSIONS].aggregate([{"$indexStats": {}}])
    async for index in cursor:
        if index["key"] == {"sourceLink.canonicalLink": 1}:
            return index["accesses"]["ops"]
    message = "No index on sourceLink.canonicalLink"
    raise AssertionError(message)


class TestAListReadsOnlyItsPage:
    """A page is read through the list's indexes, in their order: it reads about as
    many guides as it holds, however many there are, and never sorts them all."""

    _GUIDES = 60
    _PAGE = 5

    @pytest.fixture
    async def guides(self, database):
        await database[records.DOCUMENTS].delete_many({})
        start = dt.datetime.now(tz=dt.UTC)
        for n in range(self._GUIDES):
            document_id = ids.new_document_id()
            await records.create_version(
                database,
                _made_at(
                    document_id,
                    start + dt.timedelta(seconds=n),
                    {"schemes": ["a"] if n % 2 else ["b"]},
                ),
            )
            await records.create(database, _document(document_id, str(uuid.uuid4())))

    @staticmethod
    async def _profiled(database, read) -> list[dict]:
        """How Mongo read the documents collection for `read`, by its profiler."""
        await database.command("profile", 0)
        await database["system.profile"].drop()
        await database.command("profile", 2)
        try:
            await read()
        finally:
            await database.command("profile", 0)
        return [
            entry
            async for entry in database["system.profile"].find(
                {"ns": f"{database.name}.{records.DOCUMENTS}", "op": "query"}
            )
        ]

    @pytest.mark.usefixtures("guides")
    @pytest.mark.parametrize("newest_first", [True, False])
    @pytest.mark.parametrize("metadata", [{}, {"schemes": ["a"]}])
    async def test_a_page_and_the_next_are_read_in_the_indexes_order(
        self, database, metadata, newest_first
    ):
        async def read() -> None:
            first = await records.list_documents(
                database,
                metadata=metadata,
                after=None,
                limit=self._PAGE,
                newest_first=newest_first,
            )
            await records.list_documents(
                database,
                metadata=metadata,
                after=first[-1].id,
                limit=self._PAGE,
                newest_first=newest_first,
            )

        reads = await self._profiled(database, read)

        pages = [entry for entry in reads if entry["planSummary"] != "IDHACK"]
        assert len(pages) == 2
        for page in pages:
            assert "IXSCAN" in page["planSummary"]
            assert not page.get("hasSortStage")
            # Half the guides have each scheme, so a filtered page reads up to twice
            # what it holds; never every guide.
            assert page["docsExamined"] <= 2 * (self._PAGE + 1)
