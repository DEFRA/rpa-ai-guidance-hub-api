"""Creating a document from an upload, over HTTP.

The database and the staging store are stand-ins holding dictionaries, and the
conversion is stubbed: what these cases are about is the endpoint's own decisions -
which status a caller gets, what is recorded in which collection and in what order,
and what happens when the same journey is submitted twice or an attempt stopped part
way.

The save runs off a queue after the reply. A stand-in for the queue gives each job at
once to the real handler, so a case can look at what was recorded straight after
posting.

All fixture text is invented, as everywhere in this package.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import uuid
from typing import Any

import pymongo.errors
import pytest
from fastapi.testclient import TestClient

from app.common import mongo
from app.entrypoints.fastapi import app
from app.guidance import conversion, models, records, router, service
from app.guidance.documents.staging import models as staging_models
from app.guidance.documents.staging import router as staging_router
from app.guidance.parsing import errors
from app.guidance.parsing import problems as parse_problems
from app.search import search_service
from tests.fakes import search_index as fake_search_index
from tests.fakes import submitter as fake_submitter

UPLOAD = "854a1f43-aab4-4579-b166-d708c0aad436"
FILE = "bf9b3179-47d0-4104-9944-5e23421ef437"
KEY = f"{UPLOAD}/{FILE}"

DOCUMENT = uuid.UUID("0199b8a2-4c1e-7b3a-9d2f-6a1e3c5b7d90")
VERSION = uuid.UUID("0199b8a2-4c1f-7e21-8b4c-2f9a6d1e3b57")
CONTENT = f"s3://rpa-ai-guidance-hub-docs/{DOCUMENT}/{VERSION}/content.md"

# What the stored document calls itself, which is not what the author typed on the
# form: one is the cover of the .docx, the other is METADATA["title"].
COVER_TITLE = "CS Revenue Claims Processing to Final Payment Guide"

METADATA = {
    "guidanceType": "process",
    "title": "CS Revenue Claims",
    "intendedAudience": "Case workers",
    "owners": ["Revenue Claims Team"],
}

# Who was signed in, which is not who owns the document - see `records`.
AUTHOR = {"id": "dev-user-123", "displayName": "Dev User"}
# Where the maintainer says the document came from, and its canonical link.
SOURCE_LINK = (
    "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/"
    "CS%20Revenue%20Claims.docx?d=w1&web=1"
)
SOURCE_CANONICAL = (
    "https://example.sharepoint.com/teams/team1234/claims/cs%20revenue%20claims.docx"
)
# Where the maintainer says the next version came from: another edition's file.
NEXT_SOURCE_LINK = (
    "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims/2026/"
    "CS%20Revenue%20Claims%202026.docx?d=w2&web=1"
)
NEXT_SOURCE_CANONICAL = (
    "https://example.sharepoint.com/teams/team1234/claims/2026/"
    "cs%20revenue%20claims%202026.docx"
)

# A second upload: a new version of the document the first one made.
NEXT_UPLOAD = "6f1d2c3b-1e8a-4c27-9b0d-3a5f7e9c1b24"
NEXT_FILE = "7a2e9c41-5d3b-4f60-8e1a-2c4b6d8f0a13"
NEXT_VERSION = uuid.UUID("0199b8a3-0a2d-7c41-9e3b-5d7f1a3c5e79")
# A document other than the one the first upload made.
OTHER_DOCUMENT = uuid.UUID("0199b8a3-0a2e-7d52-8f4c-6e8a2b4d6f80")
NEXT_CONTENT = f"s3://rpa-ai-guidance-hub-docs/{DOCUMENT}/{NEXT_VERSION}/content.md"
# A third upload, made to replace the first version while the second was saved.
LATE_UPLOAD = "9b4e2a71-3c5d-4e8f-a1b2-c3d4e5f60718"
LATE_FILE = "2c8d4f61-7a3b-4e59-9d0c-1b2a3c4d5e6f"
LATE_VERSION = uuid.UUID("0199b8a3-0a30-7a14-8c2d-4e6f8a0b2c35")


def _request(**overrides: Any) -> dict[str, Any]:
    body = {
        "source": {
            "uploadId": UPLOAD,
            "fileId": FILE,
            "filename": "CS Revenue Claims.docx",
        },
        "metadata": METADATA,
        "versionNumber": "1.0",
        "createdBy": AUTHOR,
    }
    body.update(overrides)
    return body


def _at(document: dict[str, Any], path: str) -> Any:
    """A value by its dotted path, as Mongo addresses a nested field."""
    value: Any = document
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _ordered(documents: list[dict[str, Any]], order: Any) -> list[dict[str, Any]]:
    """`documents` in the order Mongo's `sort` argument asks for.

    Applied last key first, which is how a stable sort composes into the ordering a
    multi-key sort means.
    """
    ordered = list(documents)
    for field, direction in reversed(list(order)):
        ordered.sort(key=lambda document: document[field], reverse=direction < 0)
    return ordered


class FakeCursor:
    """What `find` answers: an ordering, then an iteration."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents

    def sort(self, order: Any) -> FakeCursor:
        self.documents = _ordered(self.documents, order)
        return self

    async def __aiter__(self) -> Any:
        for document in self.documents:
            yield document


class FakeCollection:
    """Just enough collection to hold records and find them again."""

    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []

    async def create_index(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def find_one(
        self, query: dict[str, Any], sort: Any = None
    ) -> dict[str, Any] | None:
        found = self._matching(query)
        if sort is not None:
            found = _ordered(found, sort)
        return found[0] if found else None

    def find(self, query: dict[str, Any]) -> FakeCursor:
        return FakeCursor(self._matching(query))

    async def insert_one(self, document: dict[str, Any]) -> None:
        """Refuses a second record under one `_id`, as Mongo does."""
        if any(stored["_id"] == document["_id"] for stored in self.documents):
            message = f"duplicate key: {document['_id']}"
            raise pymongo.errors.DuplicateKeyError(message)
        self.documents.append(document)

    async def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> None:
        """Sets fields on the record under the query's `_id`, whatever else the query
        asks: the conditions on what a document keeps are tested against a real
        MongoDB (`test_records`)."""
        for document in self._matching({"_id": query["_id"]}):
            document.update(update["$set"])

    def _matching(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            document
            for document in self.documents
            if all(_at(document, path) == value for path, value in query.items())
        ]


class FakeDatabase(dict):
    """A database of the two collections this endpoint writes to."""


@pytest.fixture
def collections():
    """Both collections, with the app pointed at them."""
    stored = {
        records.DOCUMENTS: FakeCollection(),
        records.VERSIONS: FakeCollection(),
    }
    database = FakeDatabase(stored)

    async def _database() -> FakeDatabase:
        return database

    app.dependency_overrides[mongo.get_db] = _database
    yield stored
    app.dependency_overrides.clear()


class FakeStaging:
    """Staged files by id. Reserving gives every file the same pair of ids, the ones
    the stubbed conversion answers with, unless a case says otherwise."""

    def __init__(self) -> None:
        self.staged: dict[str, staging_models.StagedDocument] = {}
        self.progress: list[tuple[int, int]] = []
        # The document id a reservation mints, where it is not given one.
        self.minted = DOCUMENT

    def stage(
        self,
        file_id: str = FILE,
        path: str = KEY,
        status: staging_models.ProcessingStatus = staging_models.ProcessingStatus.COMPLETE,
        processing: staging_models.Processing | None = None,
        **fields: Any,
    ) -> None:
        now = dt.datetime.now(tz=dt.UTC)
        self.staged[file_id] = staging_models.StagedDocument(
            file_id=file_id,
            processing=processing
            or staging_models.Processing(
                stage=staging_models.ProcessingStage.PARSE, status=status
            ),
            path=path,
            created_at=now,
            updated_at=now,
            **fields,
        )

    def _update(self, file_id: str, **fields: Any) -> None:
        staged = self.staged.get(file_id)
        if staged is not None:
            self.staged[file_id] = dataclasses.replace(staged, **fields)

    def _process(self, file_id: str, **fields: Any) -> None:
        staged = self.staged.get(file_id)
        if staged is not None:
            self._update(
                file_id, processing=dataclasses.replace(staged.processing, **fields)
            )

    async def get(self, file_id: str) -> staging_models.StagedDocument | None:
        return self.staged.get(file_id)

    async def reserve_ids(
        self, file_id: str, document_id: uuid.UUID | None = None
    ) -> staging_models.StagedDocument | None:
        """Reserves `document_id`, else the one it mints, and the version id the file
        was staged with, else the stubbed conversion's."""
        staged = self.staged.get(file_id)
        if staged is None or not staged.processing.is_parsed:
            return None
        if staged.document_id is None:
            self._update(
                file_id,
                document_id=document_id or self.minted,
                version_id=staged.version_id or VERSION,
            )
        return self.staged[file_id]

    async def start_saving(self, file_id: str) -> bool:
        staged = self.staged.get(file_id)
        if staged is None or staged.document_id is None:
            return False
        if (
            staged.processing.stage == staging_models.ProcessingStage.SAVE
            and staged.processing.status != staging_models.ProcessingStatus.FAILED
        ):
            return False
        self._update(
            file_id,
            processing=staging_models.Processing(
                stage=staging_models.ProcessingStage.SAVE,
                status=staging_models.ProcessingStatus.IN_PROGRESS,
                steps=staging_models.ProcessingSteps(completed=0),
            ),
        )
        return True

    async def record_save_progress(
        self, file_id: str, completed: int, total: int
    ) -> None:
        self.progress.append((completed, total))
        self._process(file_id, steps=staging_models.ProcessingSteps(completed, total))

    async def fail_saving(
        self,
        file_id: str,
        reason: str,
        code: staging_models.ProcessingErrorCode,
        problems: tuple[parse_problems.Problem, ...] = (),
    ) -> None:
        self._process(
            file_id,
            stage=staging_models.ProcessingStage.SAVE,
            status=staging_models.ProcessingStatus.FAILED,
            error=staging_models.ProcessingFailure(
                code=code, message=reason, problems=problems
            ),
        )

    async def promote(self, file_id: str) -> None:
        self._update(file_id, promoted_at=dt.datetime.now(tz=dt.UTC))
        self._process(
            file_id,
            stage=staging_models.ProcessingStage.SAVE,
            status=staging_models.ProcessingStatus.COMPLETE,
            error=None,
        )


@pytest.fixture
def staging(collections):  # noqa: ARG001 - its overrides are cleared with these
    """A staging store holding the journey's file, parsed."""
    fake = FakeStaging()
    fake.stage()
    app.dependency_overrides[staging_router.get_staging_store] = lambda: fake
    return fake


@pytest.fixture
def documents(collections):
    return collections[records.DOCUMENTS]


@pytest.fixture
def versions(collections):
    return collections[records.VERSIONS]


@pytest.fixture
def converts(mocker):
    """The conversion, answering where a version went without doing any of it."""
    return mocker.patch.object(
        router.service,
        "convert",
        return_value=models.StoredDocument(
            document_id=DOCUMENT,
            version_id=VERSION,
            content=CONTENT,
            title=COVER_TITLE,
            sections=23,
            images=45,
        ),
    )


@pytest.fixture
def search() -> fake_search_index.InMemorySearchIndex:
    return fake_search_index.InMemorySearchIndex()


@pytest.fixture
def submitter(collections, staging, search, mocker):
    """The queue's stand-in, giving each job at once to the handler.

    The links a version keeps are not what these cases are about, and need its content
    and a real database: see the conversion's cases.
    """
    mocker.patch.object(conversion.guide_links, "keep_stored")
    fake = fake_submitter.InMemorySubmitter(
        conversion.ConversionHandler(
            collections,
            staging,
            service.GuidanceService(s3_client=None),
            search,
            s3_client=None,
        )
    )
    app.dependency_overrides[router.get_conversion_submitter] = lambda: fake
    return fake


@pytest.fixture
def client(collections, converts, staging, submitter):  # noqa: ARG001 - for their effect
    """A client that does not start the app's lifespan.

    As the health and main tests build one, and for the same reason: the lifespan
    connects to MongoDB, and these cases are about the endpoint rather than about
    the service coming up.
    """
    return TestClient(app)


@pytest.fixture
def document(client, staging, converts, mocker):
    """A document made from the first upload, and the second upload staged.

    Its sections' ids are not what the version cases are about, and need the
    versions' content and a real database: see the conversion's cases.
    """
    return _made_with_next_staged(client, staging, converts, mocker, _request())


@pytest.fixture
def linked_document(client, staging, converts, mocker):
    """As `document`, with the first version's source link given."""
    return _made_with_next_staged(
        client, staging, converts, mocker, _request(sourceLink=SOURCE_LINK)
    )


def _made_with_next_staged(client, staging, converts, mocker, first):
    client.post("/guides", json=first)
    mocker.patch.object(conversion.section_ids, "of_new_version", return_value={})
    staging.minted = OTHER_DOCUMENT
    staging.stage(
        file_id=NEXT_FILE,
        path=f"{NEXT_UPLOAD}/{NEXT_FILE}",
        version_id=NEXT_VERSION,
    )
    converts.return_value = models.StoredDocument(
        document_id=DOCUMENT,
        version_id=NEXT_VERSION,
        content=NEXT_CONTENT,
        title=COVER_TITLE,
        sections=24,
        images=45,
    )
    return DOCUMENT


class TestCreatingADocument:
    def test_a_submission_is_accepted_at_once_pointing_at_its_progress(
        self, client, submitter
    ):
        """The save runs after the reply, so the reply says where to follow it: the
        file's staging record, which says how far the save has got."""
        submitter.handler = None

        response = client.post("/guides", json=_request())

        assert len(submitter.sent) == 1

        assert response.status_code == 202
        assert response.headers["Location"] == f"/guides/staging/{FILE}"
        assert response.json()["processing"]["stage"] == "save"
        assert response.json()["processing"]["status"] == "in_progress"
        assert response.json()["documentId"] == str(DOCUMENT)

    def test_once_saved_the_document_is_answered_with_the_version_it_made(self, client):
        client.post("/guides", json=_request())

        response = client.get(f"/guides/{DOCUMENT}")

        assert response.status_code == 200
        assert [version["id"] for version in response.json()["versions"]] == [
            str(VERSION)
        ]
        assert response.json()["versions"][0]["contentUrl"] == CONTENT

    def test_what_the_author_said_is_recorded_against_the_version_not_the_guide(
        self, client, documents, versions
    ):
        """Each version keeps the details given with it, and the guide's are its latest
        version's, so the guide's record keeps none."""
        client.post("/guides", json=_request())

        record = documents.documents[0]
        assert versions.documents[0]["metadata"] == METADATA
        assert record["_id"] == DOCUMENT
        assert "metadata" not in record
        assert record["source"]["uploadId"] == UPLOAD
        assert "createdAt" in record

    def test_the_version_number_the_author_gave_is_recorded_and_answered(
        self, client, versions
    ):
        """On the version, beside the guide's details rather than inside them,
        because the hub reads it."""
        client.post("/guides", json=_request(versionNumber="12.3"))

        body = client.get(f"/guides/{DOCUMENT}").json()

        assert versions.documents[0]["versionNumber"] == "12.3"
        assert body["versions"][0]["versionNumber"] == "12.3"
        assert "versionNumber" not in body["metadata"]

    def test_a_document_without_a_version_number_is_refused(self, client, documents):
        request = _request()
        del request["versionNumber"]

        response = client.post("/guides", json=request)

        assert response.status_code == 422
        assert documents.documents == []

    @pytest.mark.parametrize(
        "number",
        ["", "1", "1.", ".1", "1.0.0", "a.b", "1.x", " 1.0", "1.0 ", "1,0", "-1.0"]
        + ["+1.0", "1 .0", "\u0661.\u0660", "\u00b2.0", "1.\u00bd"],
    )
    def test_a_version_number_that_is_not_two_whole_numbers_is_refused(
        self, client, documents, number
    ):
        response = client.post("/guides", json=_request(versionNumber=number))

        assert response.status_code == 422
        assert documents.documents == []

    @pytest.mark.parametrize("number", ["1.0", "0.1", "12.3", "2024.10"])
    def test_two_whole_numbers_with_a_full_stop_between_are_accepted(
        self, client, number
    ):
        response = client.post("/guides", json=_request(versionNumber=number))

        assert response.status_code == 202

    def test_where_the_content_went_is_recorded_against_the_version(
        self, client, versions
    ):
        client.post("/guides", json=_request())

        record = versions.documents[0]
        assert record["_id"] == VERSION
        assert record[records.DOCUMENT_ID] == DOCUMENT
        assert record["contentUrl"] == CONTENT
        assert "createdAt" in record
        assert record["source"] == {"uploadId": UPLOAD, "fileId": FILE}

    def test_the_title_the_maintainer_confirmed_is_the_versions(self, client, versions):
        """One title for each version, outside the details: the guide is shown with its
        latest version's."""
        client.post("/guides", json=_request(title="CS Revenue Claims, revised"))

        body = client.get(f"/guides/{DOCUMENT}").json()

        assert versions.documents[0]["title"] == "CS Revenue Claims, revised"
        assert body["versions"][0]["title"] == "CS Revenue Claims, revised"

    def test_without_a_title_the_version_has_the_one_read_from_the_file(
        self, client, versions
    ):
        """The title the maintainer confirms starts as the file's own; a caller that
        sends none keeps that."""
        client.post("/guides", json=_request())

        assert versions.documents[0]["title"] == COVER_TITLE

    def test_the_source_link_is_kept_as_given_with_its_canonical_link(
        self, client, versions
    ):
        client.post("/guides", json=_request(sourceLink=SOURCE_LINK))

        body = client.get(f"/guides/{DOCUMENT}").json()

        assert versions.documents[0]["sourceLink"] == {
            "link": SOURCE_LINK,
            "canonicalLink": SOURCE_CANONICAL,
        }
        assert body["versions"][0]["sourceLink"] == SOURCE_LINK

    def test_without_a_source_link_the_version_has_none(self, client, versions):
        """As every version saved before there were source links."""
        client.post("/guides", json=_request())

        body = client.get(f"/guides/{DOCUMENT}").json()

        assert "sourceLink" not in versions.documents[0]
        assert body["versions"][0]["sourceLink"] is None

    def test_a_source_link_that_names_no_word_document_is_refused(
        self, client, documents
    ):
        """The details screen checks it first; this is for any other caller."""
        response = client.post(
            "/guides", json=_request(sourceLink="https://www.gov.uk/claims")
        )

        assert response.status_code == 422
        assert documents.documents == []

    @pytest.mark.parametrize("title", ["", " ", "   ", "\t\n"])
    def test_a_blank_title_is_refused(self, client, documents, title):
        """Search refuses a blank title after the save, so it is refused before."""
        response = client.post("/guides", json=_request(title=title))

        assert response.status_code == 422
        assert documents.documents == []

    def test_the_ids_are_the_ones_the_object_store_used(
        self, client, documents, versions
    ):
        """A record and a key are two spellings of one address. The document's id is
        the prefix it was written under and the version's id is the prefix beneath
        that, so a content URL can be read straight off the pair."""
        client.post("/guides", json=_request())

        document_id = documents.documents[0]["_id"]
        version_id = versions.documents[0]["_id"]

        assert versions.documents[0][records.DOCUMENT_ID] == document_id
        assert versions.documents[0]["contentUrl"] == (
            f"s3://rpa-ai-guidance-hub-docs/{document_id}/{version_id}/content.md"
        )

    def test_who_was_signed_in_is_recorded_against_the_version(self, client, versions):
        """The version's creator, which the document's owners are not: one is who
        pressed the button, the other is who is answerable for the document."""
        client.post("/guides", json=_request())

        assert versions.documents[0]["createdBy"] == AUTHOR

    def test_a_version_made_by_nobody_is_recorded_as_nobody(self, client, versions):
        """The endpoint is not authenticated yet. A version attributed to a guess
        would be worse than one attributed to no one."""
        client.post("/guides", json=_request(createdBy=None))

        assert versions.documents[0]["createdBy"] is None

    def test_the_job_carries_the_requests_trace_id(self, client, submitter):
        client.post(
            "/guides", json=_request(), headers={"x-cdp-request-id": "trace-123"}
        )

        assert json.loads(submitter.sent[0])["trace_id"] == "trace-123"


class TestFollowingTheSave:
    """The staging record says how far the save has got: a step per picture and one
    for the Markdown, then complete."""

    def test_each_step_of_the_save_is_recorded_as_it_happens(
        self, client, staging, converts
    ):
        def convert(*_args: Any, on_progress: Any = None, **_kwargs: Any) -> Any:
            for done in range(4):
                on_progress(done, 3)
            return converts.return_value

        converts.side_effect = convert

        client.post("/guides", json=_request())

        assert staging.progress == [(0, 3), (1, 3), (2, 3), (3, 3)]

    def test_a_finished_save_is_complete_and_names_its_document(self, client, staging):
        client.post("/guides", json=_request())

        response = client.get(f"/guides/staging/{FILE}")

        assert response.json()["processing"]["stage"] == "save"
        assert response.json()["processing"]["status"] == "complete"
        assert response.json()["documentId"] == str(DOCUMENT)
        assert staging.staged[FILE].promoted_at is not None


class TestSubmittingTheSameJourneyTwice:
    """A refresh, a back button, a retried request. Each of those means the same
    version, and converting a second time would spend the work to make another."""

    def test_after_the_save_the_second_submission_answers_the_document(self, client):
        client.post("/guides", json=_request())

        second = client.post("/guides", json=_request())

        assert second.status_code == 200
        assert second.json()["id"] == str(DOCUMENT)

    def test_with_another_file_of_the_upload_it_answers_the_document(
        self, client, staging, submitter
    ):
        """Finished is the save of the file the document was made from, not of the
        file this request names: no second job is started for the same upload."""
        client.post("/guides", json=_request())
        other = "0c0ffee0-47d0-4104-9944-5e23421ef437"
        staging.stage(file_id=other, path=f"{UPLOAD}/{other}")

        second = client.post(
            "/guides",
            json=_request(source={"uploadId": UPLOAD, "fileId": other}),
        )

        assert second.status_code == 200
        assert second.json()["id"] == str(DOCUMENT)
        assert len(submitter.sent) == 1

    def test_once_its_staging_record_has_expired_it_answers_the_document(
        self, client, staging
    ):
        client.post("/guides", json=_request())
        del staging.staged[FILE]

        second = client.post("/guides", json=_request())

        assert second.status_code == 200
        assert second.json()["id"] == str(DOCUMENT)

    def test_sent_again_as_its_save_commits_it_follows_the_save(
        self, client, submitter, mocker
    ):
        """The first save commits the guide after the retry looked for this upload's
        guide: the guide found by its reserved id is this upload's own."""
        client.post("/guides", json=_request())
        sent = len(submitter.sent)
        mocker.patch.object(
            records, "find_by_upload", new=mocker.AsyncMock(return_value=None)
        )

        second = client.post("/guides", json=_request())

        assert second.status_code == 202
        assert second.headers["Location"] == f"/guides/staging/{FILE}"
        assert len(submitter.sent) == sent

    def test_and_does_not_convert_again(self, client, converts):
        client.post("/guides", json=_request())
        client.post("/guides", json=_request())

        assert converts.call_count == 1

    def test_and_does_not_record_a_second_document_or_version(
        self, client, documents, versions
    ):
        client.post("/guides", json=_request())
        client.post("/guides", json=_request())

        assert len(documents.documents) == 1
        assert len(versions.documents) == 1

    def test_while_the_first_is_saving_a_second_follows_it_rather_than_start_another(
        self, client, staging, submitter
    ):
        staging.stage(
            document_id=DOCUMENT,
            version_id=VERSION,
            processing=staging_models.Processing(
                stage=staging_models.ProcessingStage.SAVE,
                status=staging_models.ProcessingStatus.IN_PROGRESS,
                steps=staging_models.ProcessingSteps(completed=12, total=74),
            ),
        )

        response = client.post("/guides", json=_request())

        assert response.status_code == 202
        assert response.headers["Location"] == f"/guides/staging/{FILE}"
        assert response.json()["processing"]["steps"] == {"completed": 12, "total": 74}
        assert submitter.sent == []


class TestWhenTheSaveFails:
    """The reply has already gone, so a failure is recorded on the staging record,
    where the caller following the save will see it."""

    @pytest.mark.parametrize(
        "error",
        [
            service.SourceRefusedError("not the bucket"),
            service.SourceMissingError("nothing there"),
            errors.DocumentParseError(
                "not a .docx", code=errors.ParseErrorCode.NOT_A_WORD_DOCUMENT
            ),
        ],
    )
    def test_the_failure_and_its_reason_are_recorded(
        self, client, converts, staging, error
    ):
        converts.side_effect = error

        response = client.post("/guides", json=_request())

        assert response.status_code == 202
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "failed")
        assert staging.staged[FILE].processing.error.message == str(error)

    def test_nothing_is_recorded_when_the_conversion_fails(
        self, client, converts, documents, versions
    ):
        """Neither half: both records are written only after the content is stored,
        so a conversion that fails must leave no record of either."""
        converts.side_effect = errors.DocumentParseError(
            "not a .docx", code=errors.ParseErrorCode.NOT_A_WORD_DOCUMENT
        )

        client.post("/guides", json=_request())

        assert documents.documents == []
        assert versions.documents == []

    def test_a_failed_save_can_be_submitted_again_and_finishes(
        self, client, converts, documents, staging
    ):
        converts.side_effect = [
            errors.DocumentParseError(
                "not a .docx", code=errors.ParseErrorCode.NOT_A_WORD_DOCUMENT
            ),
            converts.return_value,
        ]
        client.post("/guides", json=_request())

        response = client.post("/guides", json=_request())

        assert response.status_code == 202
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")
        assert [record["_id"] for record in documents.documents] == [DOCUMENT]

    def test_a_save_that_failed_after_its_document_was_committed_is_sent_again(
        self, client, converts, staging, search, submitter
    ):
        """Search refused the version after the document was committed. A second
        submission is not answered as done: its job is sent again, which gives
        search the version without converting the upload again."""
        search.failure = search_service.IndexRefusedError("422 no guide title")
        client.post("/guides", json=_request())
        search.failure = None

        response = client.post("/guides", json=_request())

        assert response.status_code == 202
        assert len(submitter.sent) == 2  # noqa: PLR2004 - the first and the second
        assert [version.id for version, _ in search.indexed] == [VERSION]
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")
        assert converts.call_count == 1

    def test_a_failed_save_sent_again_with_another_file_of_its_upload_is_finished(
        self, client, staging, search
    ):
        """The journey sends one file per upload. A caller that sends another file of
        the same upload, while the first one's save is unfinished, finishes that save
        under the first file's ids, rather than start one the document cannot take."""
        search.failure = search_service.IndexRefusedError("422 no guide title")
        client.post("/guides", json=_request())
        search.failure = None
        other = "0c0ffee0-47d0-4104-9944-5e23421ef437"
        staging.stage(file_id=other, path=f"{UPLOAD}/{other}")

        response = client.post(
            "/guides", json=_request(source={"uploadId": UPLOAD, "fileId": other})
        )

        assert response.headers["Location"] == f"/guides/staging/{FILE}"
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")
        assert [version.id for version, _ in search.indexed] == [VERSION]


class TestWhenTheSaveCannotBeStarted:
    """The job never reached the queue, so nothing will ever do the work: the caller
    is told, and the record says so rather than show a save under way for ever."""

    def test_a_queue_that_refuses_the_job_is_a_service_unavailable(
        self, client, staging, submitter
    ):
        submitter.refusal = RuntimeError("queue unreachable")

        response = client.post("/guides", json=_request())

        assert response.status_code == 503
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "failed")
        assert (
            staging.staged[FILE].processing.error.message
            == "The conversion could not be started"
        )
        assert staging.staged[FILE].processing.error.code == "not_started"

    def test_it_can_be_submitted_again_once_the_queue_is_back(
        self, client, staging, submitter
    ):
        submitter.refusal = RuntimeError("queue unreachable")
        client.post("/guides", json=_request())
        submitter.refusal = None

        response = client.post("/guides", json=_request())

        assert response.status_code == 202
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")


class TestTheUploadIsTheStagedOne:
    """The file is named by its id, and read from its staging record: never from a
    location the caller supplies."""

    def test_the_file_is_converted_from_where_it_was_staged(self, client, converts):
        client.post("/guides", json=_request())

        source_url = converts.call_args.args[0]
        assert source_url.endswith(f"/{KEY}")
        assert source_url.startswith("s3://")

    def test_a_file_that_was_never_staged_is_not_found(self, client, staging):
        staging.staged.clear()

        response = client.post("/guides", json=_request())

        assert response.status_code == 404

    def test_a_file_from_another_upload_is_a_bad_request(self, client, staging):
        staging.stage(path=f"another-upload/{FILE}")

        response = client.post("/guides", json=_request())

        assert response.status_code == 400

    @pytest.mark.parametrize(
        "status",
        [
            staging_models.ProcessingStatus.PENDING,
            staging_models.ProcessingStatus.IN_PROGRESS,
            staging_models.ProcessingStatus.FAILED,
        ],
    )
    def test_a_file_that_has_not_parsed_is_a_conflict(
        self, client, staging, converts, status
    ):
        staging.stage(status=status)

        response = client.post("/guides", json=_request())

        assert response.status_code == 409
        converts.assert_not_called()


class TestTheIdsAreReservedOnce:
    """The document and version ids come from the staging record, so every attempt
    at one upload writes under the same ones."""

    def test_the_content_is_stored_under_the_reserved_ids(self, client, converts):
        client.post("/guides", json=_request())

        assert converts.call_args.kwargs["document_id"] == DOCUMENT
        assert converts.call_args.kwargs["version_id"] == VERSION

    def test_the_records_are_written_bottom_up(self, client, mocker):
        """The version once its content is stored, then the document, which commits
        it."""
        order = mocker.Mock()
        order.attach_mock(mocker.spy(records, "create_version"), "version")
        order.attach_mock(mocker.spy(records, "create"), "document")

        client.post("/guides", json=_request())

        assert [name for name, *_ in order.mock_calls] == ["version", "document"]

    def test_an_attempt_that_stopped_after_its_version_is_finished(
        self, client, documents, versions
    ):
        """The earlier attempt stored the content and recorded the version, then
        failed before the document. Submitting again commits the document, and keeps
        the version it found rather than recording a second."""
        earlier = {
            "_id": VERSION,
            records.DOCUMENT_ID: DOCUMENT,
            "contentUrl": CONTENT,
            "title": COVER_TITLE,
            "createdBy": None,
            "createdAt": dt.datetime(2026, 10, 5, 9, 0, tzinfo=dt.UTC),
        }
        versions.documents.append(earlier)

        response = client.post("/guides", json=_request())

        assert response.status_code == 202
        assert [record["_id"] for record in documents.documents] == [DOCUMENT]
        assert versions.documents == [earlier]

    def test_a_version_id_taken_by_another_document_fails_the_save(
        self, client, versions, documents, staging
    ):
        """No attempt at this document could have recorded that, so it is a fault
        rather than an earlier attempt's work - and nothing is committed."""
        versions.documents.append(
            {
                "_id": VERSION,
                records.DOCUMENT_ID: "another",
                "contentUrl": "s3://rpa-ai-guidance-hub-docs/another/content.md",
                "title": None,
                "createdBy": None,
                "createdAt": dt.datetime(2026, 10, 5, 9, 0, tzinfo=dt.UTC),
            }
        )

        client.post("/guides", json=_request())

        assert documents.documents == []
        processing = staging.staged[FILE].processing
        assert (processing.stage, processing.status) == ("save", "failed")


class TestTheStagedFileIsPromoted:
    """Once the document is committed the staged file has been promoted to it, and
    its staging record says so - so a record with ids but no promotion is an attempt
    that never committed."""

    def test_once_the_document_is_committed(self, client, staging):
        client.post("/guides", json=_request())

        assert staging.staged[FILE].promoted_at is not None

    def test_failing_to_mark_it_leaves_the_job_to_be_delivered_again(
        self, client, staging, documents, submitter, mocker
    ):
        """The document is safe, but whoever follows the save is waiting on the mark."""
        mocker.patch.object(staging, "promote", side_effect=RuntimeError("Mongo away"))

        client.post("/guides", json=_request())

        assert [record["_id"] for record in documents.documents] == [DOCUMENT]
        assert [str(failure) for failure in submitter.left] == ["Mongo away"]

    def test_not_when_the_conversion_fails(self, client, staging, converts):
        """Nothing was committed: the record keeps its ids for the next attempt, and
        is not promoted."""
        converts.side_effect = errors.DocumentParseError(
            "not a .docx", code=errors.ParseErrorCode.NOT_A_WORD_DOCUMENT
        )

        client.post("/guides", json=_request())

        assert staging.staged[FILE].document_id == DOCUMENT
        assert staging.staged[FILE].promoted_at is None


class TestReadingADocumentBack:
    def test_a_document_that_was_created(self, client):
        client.post("/guides", json=_request())

        response = client.get(f"/guides/{DOCUMENT}")

        assert response.status_code == 200
        assert response.json()["metadata"] == {"schemeYear": 2026, **METADATA}
        assert [version["id"] for version in response.json()["versions"]] == [
            str(VERSION)
        ]

    def test_its_details_are_those_of_the_newest_version_it_answers(
        self, client, versions, mocker
    ):
        """Though that version was saved after the document was read."""
        client.post("/guides", json=_request())
        first = versions.documents[0]
        newer = {
            **first,
            "_id": NEXT_VERSION,
            "createdAt": first["createdAt"] + dt.timedelta(seconds=1),
            "metadata": {**METADATA, "guidanceType": "policy"},
        }
        read_versions = records.versions_of

        async def saved_meanwhile(database, document_id):
            versions.documents.append(newer)
            return await read_versions(database, document_id)

        mocker.patch.object(records, "versions_of", new=saved_meanwhile)

        body = client.get(f"/guides/{DOCUMENT}").json()

        assert body["versions"][0]["id"] == str(NEXT_VERSION)
        assert body["metadata"]["guidanceType"] == "policy"

    def test_a_document_that_never_was(self, client):
        assert client.get(f"/guides/{uuid.uuid4()}").status_code == 404

    def test_an_id_that_is_not_a_uuid_is_refused_before_anything_is_looked_up(
        self, client, mocker
    ):
        """No document could have such an id, so there is nothing to look for."""
        find = mocker.spy(records, "find")

        response = client.get("/guides/no-such-document")

        assert response.status_code == 422
        find.assert_not_called()

    def test_its_content_is_the_newest_versions_as_it_is_stored(self, client, mocker):
        """As stored rather than re-rendered: what the file says about its pictures
        resolves against the URL it was read from, so a caller keeping that URL needs
        nothing else."""
        client.post("/guides", json=_request())
        mocker.patch.object(router.store, "read", return_value=b"# CS Revenue Claims")

        response = client.get(f"/guides/{DOCUMENT}/content")

        assert response.status_code == 200
        assert response.text == "# CS Revenue Claims"

    def test_a_link_in_its_content_to_a_guide_in_the_hub_points_at_its_page(
        self, client, mocker
    ):
        """Named by the source link of one of that guide's versions, a link opens the
        guide in the hub rather than the document in SharePoint."""
        linked = uuid.uuid4()
        form = "https://example.sharepoint.com/:w:/r/teams/Team1234/Form.docx?d=w1"
        canonical = "https://example.sharepoint.com/teams/team1234/form.docx"
        client.post("/guides", json=_request())
        mocker.patch.object(
            router.store, "read", return_value=f"Fill in [the form]({form}).".encode()
        )
        known = mocker.patch.object(
            records, "guides_known_by", return_value={canonical: linked}
        )
        # No maintainer chose a guide for it: the stand-in database keeps no choices.
        mocker.patch.object(router.links.link_choices, "of", return_value={})

        response = client.get(f"/guides/{DOCUMENT}/content")

        assert (
            response.text == f"Fill in [the form](/guides/{linked}?link={VERSION}.1)."
        )
        assert known.await_args.args[1] == {canonical}

    def test_the_content_of_a_document_that_never_was(self, client):
        assert client.get(f"/guides/{uuid.uuid4()}/content").status_code == 404

    def test_the_content_of_an_id_that_is_not_a_uuid_is_refused(self, client, mocker):
        latest = mocker.spy(records, "latest_version")

        response = client.get("/guides/no-such-document/content")

        assert response.status_code == 422
        latest.assert_not_called()

    def test_a_version_recorded_but_whose_content_has_gone(self, client, mocker):
        """The record points at something that is not there. Not a 404, which would
        say the document does not exist when it does."""
        client.post("/guides", json=_request())
        mocker.patch.object(router.store, "read", return_value=None)

        response = client.get(f"/guides/{DOCUMENT}/content")

        assert response.status_code == 502


class TestAddingAVersionToADocument:
    """An upload that updates a guide is saved as its document's newest version, and
    followed as a new document's save is."""

    @staticmethod
    def _next(**overrides: Any) -> dict[str, Any]:
        """The second upload, replacing the first version."""
        return _request(
            **{
                "source": {"uploadId": NEXT_UPLOAD, "fileId": NEXT_FILE},
                "versionNumber": "2.0",
                "replacesVersionId": str(VERSION),
                **overrides,
            }
        )

    def test_it_is_accepted_at_once_pointing_at_its_progress(
        self, client, document, submitter
    ):
        submitter.handler = None

        response = client.post(f"/guides/{document}/versions", json=self._next())

        assert response.status_code == 202
        assert response.headers["Location"] == f"/guides/staging/{NEXT_FILE}"
        assert response.json()["processing"]["stage"] == "save"
        assert response.json()["processing"]["status"] == "in_progress"

    def test_its_progress_names_the_document(self, client, document, submitter):
        """The staging record says which document the file is saved into, while it is
        saved and after."""
        submitter.handler = None

        response = client.post(f"/guides/{document}/versions", json=self._next())

        assert response.json()["documentId"] == str(document)
        progress = client.get(f"/guides/staging/{NEXT_FILE}")
        assert progress.json()["documentId"] == str(document)

    def test_an_upload_being_made_into_another_document_is_a_conflict(
        self, client, document, staging, submitter
    ):
        """Submitted as a new guide first, say, then as a version of this one."""
        staging.stage(
            file_id=NEXT_FILE,
            path=f"{NEXT_UPLOAD}/{NEXT_FILE}",
            document_id=OTHER_DOCUMENT,
            version_id=NEXT_VERSION,
        )

        response = client.post(f"/guides/{document}/versions", json=self._next())

        assert response.status_code == 409
        assert len(submitter.sent) == 1

    def test_its_file_sent_again_as_a_new_guide_is_a_conflict(
        self, client, document, submitter
    ):
        """The queue refused the version's job, so its ids stay reserved for this
        guide: saving the file as a new guide would make a live version of this one."""
        submitter.refusal = RuntimeError("queue refused")
        refused = client.post(f"/guides/{document}/versions", json=self._next())
        submitter.refusal = None
        sent = len(submitter.sent)

        response = client.post(
            "/guides",
            json=_request(source={"uploadId": NEXT_UPLOAD, "fileId": NEXT_FILE}),
        )

        assert refused.status_code == 503
        assert response.status_code == 409
        assert len(submitter.sent) == sent

    def test_the_upload_is_converted_into_the_document(
        self, client, document, converts
    ):
        client.post(f"/guides/{document}/versions", json=self._next())

        assert converts.call_args.kwargs["document_id"] == document
        assert converts.call_args.kwargs["version_id"] == NEXT_VERSION

    def test_its_job_names_the_version_it_replaces(self, client, document, submitter):
        client.post(f"/guides/{document}/versions", json=self._next())

        assert json.loads(submitter.sent[-1])["follows"] == str(VERSION)

    def test_once_saved_it_is_the_documents_newest_version(self, client, document):
        client.post(f"/guides/{document}/versions", json=self._next())

        versions = client.get(f"/guides/{document}").json()["versions"]

        assert [version["id"] for version in versions] == [
            str(NEXT_VERSION),
            str(VERSION),
        ]
        assert versions[0]["versionNumber"] == "2.0"

    def test_no_second_document_is_recorded(self, client, document, documents):
        client.post(f"/guides/{document}/versions", json=self._next())

        assert [record["_id"] for record in documents.documents] == [document]
        assert _at(documents.documents[0], "source.uploadId") == UPLOAD

    def test_search_is_given_the_new_version(self, client, document, search):
        client.post(f"/guides/{document}/versions", json=self._next())

        assert [version.id for version, _ in search.indexed] == [VERSION, NEXT_VERSION]

    @pytest.mark.usefixtures("document")
    def test_a_document_that_never_was_is_not_found(self, client, submitter):
        response = client.post(f"/guides/{OTHER_DOCUMENT}/versions", json=self._next())

        assert response.status_code == 404
        assert len(submitter.sent) == 1

    def test_a_version_replacing_one_no_longer_the_latest_is_a_conflict(
        self, client, document, staging, submitter
    ):
        """Another version was saved after the maintainer chose the one to replace. The
        answer names it, so the maintainer can be told."""
        client.post(f"/guides/{document}/versions", json=self._next())
        sent = len(submitter.sent)
        staging.stage(
            file_id=LATE_FILE,
            path=f"{LATE_UPLOAD}/{LATE_FILE}",
            version_id=LATE_VERSION,
        )

        response = client.post(
            f"/guides/{document}/versions",
            json=self._next(source={"uploadId": LATE_UPLOAD, "fileId": LATE_FILE}),
        )

        assert response.status_code == 409
        assert response.json()["detail"]["latestVersionId"] == str(NEXT_VERSION)
        assert len(submitter.sent) == sent

    def test_a_version_that_does_not_name_the_version_it_replaces_is_refused(
        self, client, document, submitter
    ):
        body = self._next()
        del body["replacesVersionId"]

        response = client.post(f"/guides/{document}/versions", json=body)

        assert response.status_code == 422
        assert len(submitter.sent) == 1

    def test_a_version_whose_source_link_names_no_word_document_is_refused(
        self, client, document, submitter
    ):
        response = client.post(
            f"/guides/{document}/versions",
            json=self._next(sourceLink="https://example.sharepoint.com/:f:/r/teams/T"),
        )

        assert response.status_code == 422
        assert len(submitter.sent) == 1

    def test_each_version_keeps_its_own_source_link(
        self, client, linked_document, versions
    ):
        client.post(
            f"/guides/{linked_document}/versions",
            json=self._next(sourceLink=NEXT_SOURCE_LINK),
        )

        stored = {version["_id"]: version for version in versions.documents}
        body = client.get(f"/guides/{linked_document}").json()

        assert stored[NEXT_VERSION]["sourceLink"] == {
            "link": NEXT_SOURCE_LINK,
            "canonicalLink": NEXT_SOURCE_CANONICAL,
        }
        assert stored[VERSION]["sourceLink"] == {
            "link": SOURCE_LINK,
            "canonicalLink": SOURCE_CANONICAL,
        }
        assert [version["sourceLink"] for version in body["versions"]] == [
            NEXT_SOURCE_LINK,
            SOURCE_LINK,
        ]

    def test_a_version_without_a_source_link_does_not_take_the_one_before(
        self, client, linked_document, versions
    ):
        client.post(f"/guides/{linked_document}/versions", json=self._next())

        stored = {version["_id"]: version for version in versions.documents}
        body = client.get(f"/guides/{linked_document}").json()

        assert "sourceLink" not in stored[NEXT_VERSION]
        assert [version["sourceLink"] for version in body["versions"]] == [
            None,
            SOURCE_LINK,
        ]

    def test_a_version_with_a_blank_title_is_refused(self, client, document, submitter):
        response = client.post(
            f"/guides/{document}/versions", json=self._next(title="   ")
        )

        assert response.status_code == 422
        assert len(submitter.sent) == 1

    def test_submitted_again_it_answers_the_document(self, client, document):
        client.post(f"/guides/{document}/versions", json=self._next())

        second = client.post(f"/guides/{document}/versions", json=self._next())

        assert second.status_code == 200
        assert second.json()["id"] == str(document)

    def test_sent_again_as_its_save_commits_it_follows_the_save(
        self, client, document, submitter, mocker
    ):
        """The first save commits the version after the retry looked for this
        upload's version: the latest version is then this upload's own."""
        client.post(f"/guides/{document}/versions", json=self._next())
        sent = len(submitter.sent)
        mocker.patch.object(
            records, "file_saved_as_version", new=mocker.AsyncMock(return_value=None)
        )

        second = client.post(f"/guides/{document}/versions", json=self._next())

        assert second.status_code == 202
        assert second.headers["Location"] == f"/guides/staging/{NEXT_FILE}"
        assert len(submitter.sent) == sent

    def test_once_its_staging_record_has_expired_it_answers_the_document(
        self, client, document, staging
    ):
        client.post(f"/guides/{document}/versions", json=self._next())
        del staging.staged[NEXT_FILE]

        second = client.post(f"/guides/{document}/versions", json=self._next())

        assert second.status_code == 200
        assert second.json()["id"] == str(document)

    def test_with_another_file_of_the_upload_it_answers_the_document(
        self, client, document, staging, submitter
    ):
        client.post(f"/guides/{document}/versions", json=self._next())
        sent = len(submitter.sent)
        other = "3e5a7c91-2b4d-4f68-8a0c-1e3f5b7d9a24"
        staging.stage(file_id=other, path=f"{NEXT_UPLOAD}/{other}")

        second = client.post(
            f"/guides/{document}/versions",
            json=self._next(source={"uploadId": NEXT_UPLOAD, "fileId": other}),
        )

        assert second.status_code == 200
        assert second.json()["id"] == str(document)
        assert len(submitter.sent) == sent

    def test_while_the_first_is_saving_a_second_follows_it_rather_than_start_another(
        self, client, document, staging, submitter
    ):
        staging.stage(
            file_id=NEXT_FILE,
            path=f"{NEXT_UPLOAD}/{NEXT_FILE}",
            document_id=document,
            version_id=NEXT_VERSION,
            processing=staging_models.Processing(
                stage=staging_models.ProcessingStage.SAVE,
                status=staging_models.ProcessingStatus.IN_PROGRESS,
                steps=staging_models.ProcessingSteps(completed=12, total=74),
            ),
        )
        sent = len(submitter.sent)

        response = client.post(f"/guides/{document}/versions", json=self._next())

        assert response.status_code == 202
        assert response.headers["Location"] == f"/guides/staging/{NEXT_FILE}"
        assert response.json()["processing"]["steps"] == {"completed": 12, "total": 74}
        assert len(submitter.sent) == sent

    def test_a_failed_save_can_be_submitted_again_and_finishes(
        self, client, document, converts, staging, versions
    ):
        converts.side_effect = [
            errors.DocumentParseError(
                "not a .docx", code=errors.ParseErrorCode.NOT_A_WORD_DOCUMENT
            ),
            converts.return_value,
        ]
        client.post(f"/guides/{document}/versions", json=self._next())

        response = client.post(f"/guides/{document}/versions", json=self._next())

        assert response.status_code == 202
        processing = staging.staged[NEXT_FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")
        assert [record["_id"] for record in versions.documents] == [
            VERSION,
            NEXT_VERSION,
        ]

    def test_a_save_that_failed_after_its_version_was_recorded_is_sent_again(
        self, client, document, converts, staging, search, submitter
    ):
        """Search refused the version after it was recorded. Its job is sent again,
        which gives search the version without converting the upload again."""
        search.failure = search_service.IndexRefusedError("422 no guide title")
        client.post(f"/guides/{document}/versions", json=self._next())
        search.failure = None
        sent, converted = len(submitter.sent), converts.call_count

        response = client.post(f"/guides/{document}/versions", json=self._next())

        assert response.status_code == 202
        assert len(submitter.sent) == sent + 1
        assert converts.call_count == converted
        assert [version.id for version, _ in search.indexed] == [VERSION, NEXT_VERSION]
        processing = staging.staged[NEXT_FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")

    def test_a_failed_save_sent_again_with_another_file_of_its_upload_is_finished(
        self, client, document, staging, search
    ):
        """It finishes the first file's save, as `POST /guides` does, rather than start
        a second version."""
        search.failure = search_service.IndexRefusedError("422 no guide title")
        client.post(f"/guides/{document}/versions", json=self._next())
        search.failure = None
        other = "3e5a7c91-2b4d-4f68-8a0c-1e3f5b7d9a24"
        staging.stage(
            file_id=other,
            path=f"{NEXT_UPLOAD}/{other}",
            version_id=uuid.UUID("0199b8a3-0a2f-7e63-9a5d-7f9b3c5e7a91"),
        )

        response = client.post(
            f"/guides/{document}/versions",
            json=self._next(source={"uploadId": NEXT_UPLOAD, "fileId": other}),
        )

        assert response.headers["Location"] == f"/guides/staging/{NEXT_FILE}"
        processing = staging.staged[NEXT_FILE].processing
        assert (processing.stage, processing.status) == ("save", "complete")
        assert [version.id for version, _ in search.indexed] == [VERSION, NEXT_VERSION]

    def test_submitted_again_it_saves_no_second_version(
        self, client, document, versions, converts
    ):
        client.post(f"/guides/{document}/versions", json=self._next())
        client.post(f"/guides/{document}/versions", json=self._next())

        assert len(versions.documents) == 2
        assert converts.call_count == 2


class TestCheckingASourceLink:
    """The details screen asks before it takes the link, so the rule is the API's
    alone."""

    def test_a_link_to_a_named_word_document_answers_its_canonical_link(self, client):
        response = client.post(
            "/guides/source-link-checks",
            json={
                "link": "https://example.sharepoint.com/:w:/r/teams/Team1234/"
                "Claims/The%20Claim%20Form.docx?web=1"
            },
        )

        assert (response.status_code, response.json()) == (
            200,
            {
                "canonicalLink": "https://example.sharepoint.com/teams/team1234/"
                "claims/the%20claim%20form.docx",
                "refusal": None,
            },
        )

    def test_any_other_link_answers_why_it_is_refused(self, client):
        response = client.post(
            "/guides/source-link-checks", json={"link": "https://www.gov.uk/claims"}
        )

        assert (response.status_code, response.json()) == (
            200,
            {"canonicalLink": None, "refusal": "not-sharepoint"},
        )
