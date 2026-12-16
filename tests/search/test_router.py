"""Searching one guide, and finding guides by title, over HTTP; the search service is
stubbed.

All fixture text is invented.
"""

from __future__ import annotations

import httpx2
import pytest

from app import config
from app.entrypoints import fastapi as entrypoint
from app.guidance import ids
from app.search import guide_search, router, search_service, title_search

BREACHES = "OHF Riverbank and Pond Breaches and Reductions"


class _StubSearch:
    """A search service that answers what it is given, and remembers what it was asked;
    or fails, wherever it is asked, when it has a failure."""

    def __init__(self) -> None:
        self.matches: guide_search.GuideMatches | None = None
        self.titles: tuple[title_search.GuideTitle, ...] = ()
        self.failure: Exception | None = None
        self.asked: list[tuple[object, ...]] = []

    async def in_guide(
        self, guide_id: ids.DocumentId, words: str
    ) -> guide_search.GuideMatches | None:
        self.asked.append((guide_id, words))
        if self.failure is not None:
            raise self.failure
        return self.matches

    async def like(self, title: str, limit: int) -> tuple[title_search.GuideTitle, ...]:
        self.asked.append((title, limit))
        if self.failure is not None:
            raise self.failure
        return self.titles


@pytest.fixture
def search():
    stub = _StubSearch()
    getters = (router.get_guide_search, router.get_title_search)
    for getter in getters:
        entrypoint.app.dependency_overrides[getter] = lambda: stub
    yield stub
    for getter in getters:
        entrypoint.app.dependency_overrides.pop(getter, None)


@pytest.fixture
async def client():
    transport = httpx2.ASGITransport(app=entrypoint.app)
    async with httpx2.AsyncClient(
        transport=transport, base_url="http://test"
    ) as http_client:
        yield http_client


class TestSearchingOneGuide:
    async def test_answers_where_the_search_service_found_the_words(
        self, client, search
    ):
        guide, version = ids.new_document_id(), ids.new_version_id()
        search.matches = guide_search.GuideMatches(
            version_id=version,
            sections=(
                guide_search.SectionMatches(
                    "1-paying",
                    (
                        guide_search.Match(2, 5, "Pay"),
                        guide_search.Match(11, 14, "pay"),
                    ),
                ),
            ),
        )

        response = await client.get(f"/guides/{guide}/search", params={"q": "pay"})

        assert response.status_code == 200
        assert response.json() == {
            "versionId": str(version),
            "sections": [
                {
                    "anchor": "1-paying",
                    "matches": [
                        {"start": 2, "end": 5, "text": "Pay"},
                        {"start": 11, "end": 14, "text": "pay"},
                    ],
                }
            ],
        }
        assert search.asked == [(guide, "pay")]

    @pytest.mark.usefixtures("search")
    async def test_of_a_guide_the_search_service_does_not_have_is_not_found(
        self, client
    ):
        response = await client.get(
            f"/guides/{ids.new_document_id()}/search", params={"q": "pay"}
        )

        assert response.status_code == 404

    async def test_of_more_characters_than_the_search_service_takes_is_refused(
        self, client, search
    ):
        response = await client.get(
            f"/guides/{ids.new_document_id()}/search", params={"q": "p" * 501}
        )

        assert response.status_code == 422
        assert search.asked == []

    async def test_is_a_bad_gateway_when_the_search_service_fails(self, client, search):
        search.failure = search_service.SearchServiceError(_UNAVAILABLE)

        response = await client.get(
            f"/guides/{ids.new_document_id()}/search", params={"q": "pay"}
        )

        assert (response.status_code, response.json()) == (
            502,
            {"detail": "The search service is not available"},
        )


class TestFindingGuidesByTitle:
    async def test_answers_the_guides_the_search_service_found(self, client, search):
        meant = ids.new_document_id()
        search.titles = (title_search.GuideTitle(meant, BREACHES),)

        response = await client.get("/search/titles", params={"q": "reducions"})

        assert response.status_code == 200
        assert response.json() == {
            "items": [{"guideId": str(meant), "title": BREACHES}]
        }

    async def test_asks_for_ten_guides_unless_told(self, client, search):
        await client.get("/search/titles", params={"q": "reductions"})

        assert search.asked == [("reductions", 10)]

    async def test_asks_for_no_more_guides_than_asked_for(self, client, search):
        await client.get("/search/titles", params={"q": "reductions", "limit": 2})

        assert search.asked == [("reductions", 2)]

    async def test_is_a_bad_gateway_when_the_search_service_fails(self, client, search):
        search.failure = search_service.SearchServiceError(_UNAVAILABLE)

        response = await client.get("/search/titles", params={"q": "reductions"})

        assert (response.status_code, response.json()) == (
            502,
            {"detail": "The search service is not available"},
        )


class TestTheSearchesAskTheSearchService:
    def test_search_in_one_guide_asks_it_at_its_address(self, mocker):
        _configure(mocker, search_api_base_url="http://search.test")
        search_api = mocker.patch.object(search_service, "SearchServiceGuideSearch")

        chosen = router.get_guide_search()

        assert chosen is search_api.return_value
        search_api.assert_called_once_with("http://search.test")

    def test_finding_guides_by_title_asks_it_at_its_address(self, mocker):
        _configure(mocker, search_api_base_url="http://search.test")
        search_api = mocker.patch.object(search_service, "SearchServiceTitleSearch")

        chosen = router.get_title_search()

        assert chosen is search_api.return_value
        search_api.assert_called_once_with("http://search.test")


_UNAVAILABLE = "The search service answered 503"


def _configure(mocker, *, search_api_base_url: str) -> None:
    mocker.patch.object(
        config,
        "get_config",
        return_value=config.get_config().model_copy(
            update={"search_api_base_url": search_api_base_url}
        ),
    )
