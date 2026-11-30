"""Rebuilding the search index, over HTTP, for the hub's admins.

The caller is the UI, which enforces `Hub.Admin` and vouches for the user; the API
only knows the caller is the UI, so `requestedBy` is for the log.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import fastapi

from app import config
from app.admin import rebuild, schemas, tasks
from app.common import mongo
from app.search import search_service

if TYPE_CHECKING:
    import pymongo.asynchronous.database

router = fastapi.APIRouter(prefix="/admin/search-index", tags=["admin"])

Database = Annotated[
    "pymongo.asynchronous.database.AsyncDatabase", fastapi.Depends(mongo.get_db)
]


def get_search_index() -> search_service.SearchServiceIndex:
    return search_service.SearchServiceIndex(config.get_config().search_api_base_url)


SearchIndex = Annotated[
    search_service.SearchServiceIndex, fastapi.Depends(get_search_index)
]


@router.post("/rebuild", status_code=fastapi.status.HTTP_201_CREATED)
async def rebuild_search_index(
    request: schemas.RebuildRequest, database: Database, search: SearchIndex
) -> schemas.RebuildStarted:
    """Give the search service every guide's latest version again, as a save does. It
    deletes nothing first, and answers at once: the log says how it went."""
    tasks.start(
        rebuild.rebuild,
        database,
        search,
        request.requested_by,
        config.get_config().search_rebuild_concurrency,
    )
    return schemas.RebuildStarted()
