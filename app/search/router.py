"""Search in one guide, and finding guides by title, over HTTP: each asks the search
service."""

from __future__ import annotations

import logging
from typing import Annotated

import fastapi

from app import config
from app.guidance import ids
from app.search import guide_search, schemas, search_service, title_search

logger = logging.getLogger(__name__)

router = fastapi.APIRouter(prefix="/guides", tags=["search"])
# Not under /guides, where GET /guides/{document_id} would take "titles" for an id.
titles_router: fastapi.APIRouter = fastapi.APIRouter(prefix="/search", tags=["search"])


def get_guide_search() -> guide_search.GuideSearch:
    """Search in one guide, by the search service."""
    return search_service.SearchServiceGuideSearch(
        config.get_config().search_api_base_url
    )


GuideSearch = Annotated[guide_search.GuideSearch, fastapi.Depends(get_guide_search)]


@router.get("/{document_id}/search")
async def search_one_guide(
    document_id: ids.DocumentId,
    q: Annotated[str, fastapi.Query(max_length=500, description="The words to find")],
    search: GuideSearch,
) -> schemas.GuideMatches:
    """Where the words are in the guide's latest version: in each section that holds
    them."""
    try:
        found = await search.in_guide(document_id, q)
    except search_service.SearchServiceError as failed:
        raise _search_service_unavailable(failed) from failed
    if found is None:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"No guide {document_id}",
        )
    return schemas.GuideMatches.from_model(found)


def get_title_search() -> title_search.TitleSearch:
    """Finding guides by title, by the search service."""
    return search_service.SearchServiceTitleSearch(
        config.get_config().search_api_base_url
    )


TitleSearch = Annotated[title_search.TitleSearch, fastapi.Depends(get_title_search)]


@titles_router.get("/titles")
async def find_guides_by_title(
    q: Annotated[
        str,
        fastapi.Query(
            min_length=1, max_length=500, description="A title, or words like it"
        ),
    ],
    search: TitleSearch,
    limit: Annotated[
        int, fastapi.Query(ge=1, le=50, description="How many guides to answer at most")
    ] = 10,
) -> schemas.GuideTitles:
    """The guides with titles like the words, the likest first: with a typo, half a
    word, the words in another order, or only some of them."""
    try:
        found = await search.like(q, limit)
    except search_service.SearchServiceError as failed:
        raise _search_service_unavailable(failed) from failed
    return schemas.GuideTitles.from_model(found)


def _search_service_unavailable(
    failed: search_service.SearchServiceError,
) -> fastapi.HTTPException:
    """A 502: the search service failed, not this API. Its address stays in the log."""
    logger.warning("%s", failed)
    return fastapi.HTTPException(
        status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
        detail="The search service is not available",
    )
