import asyncio
import copy
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from logging import getLogger
from typing import Any

import fastapi
import fastapi.security
import pymongo.asynchronous.database
import uvicorn

from app import config as app_config
from app.admin import router as admin_router
from app.admin import tasks as admin_tasks
from app.auth import service as auth_service
from app.background import consumer, sqs
from app.common import aws, log_utils, metrics, mongo, mongo_timeouts, s3, tracing
from app.guidance import conversion, guide_links, link_choices, records, service
from app.guidance import router as guidance_router
from app.guidance.documents.staging import router as staging_router
from app.guidance.documents.staging import store as staging_store
from app.guide_batches import router as batches_router
from app.guide_batches import store as batch_store
from app.health import router as health_router
from app.preferences import router as preferences_router
from app.reference import router as reference_router
from app.review import router as review_router
from app.search import router as search_router
from app.search import search_service
from app.users import records as user_records
from app.users import router as users_router

logger = getLogger(__name__)


@asynccontextmanager
async def lifespan(application: fastapi.FastAPI) -> AsyncGenerator[None]:
    if app_config.get_config().use_auth:
        logger.info("Using WebIdentity authentication for API routes")
    aws.require_credentials()
    metrics.configure(enabled=app_config.get_config().enable_metrics)

    client = await mongo.get_mongo_client()
    logger.info("MongoDB client connected")

    # Made at startup rather than on the first write, so that whatever races the
    # first two requests is racing an index that already exists.
    database = await mongo.get_db(client)
    await records.ensure_indexes(database)
    await user_records.ensure_indexes(database)
    await guide_links.ensure_indexes(database)
    await link_choices.ensure_indexes(database)
    await batch_store.ensure_indexes(database)
    await user_records.convert_pins_kept_as_ids(database)
    await records.refresh_every_current(database)

    s3_client = s3.get_s3_client()
    # In the background, as it reads every such guide's content: no request waits.
    admin_tasks.start(guide_links.refresh_out_of_date, database, s3_client)

    working = _working_the_queue(application, database, s3_client)
    try:
        yield
    finally:
        # Before Mongo closes: a rebuild reads from it.
        await admin_tasks.cancel_all()
        await working.stop()
        # After the consumer, whose handled messages' metrics may still be queued.
        await asyncio.to_thread(metrics.drain)
        if client:
            await client.close()
            logger.info("MongoDB client closed")


def _working_the_queue(
    application: fastapi.FastAPI,
    database: pymongo.asynchronous.database.AsyncDatabase,
    s3_client: Any,
) -> consumer.Consumer:
    """Start converting uploads off the queue, and send requests' jobs to it."""
    config = app_config.get_config()
    url = config.conversions_sqs_queue_url
    logger.info("Working the queue %s", url)
    queue = sqs.SqsQueue(
        sqs.client(), url, polling_threads=config.conversions_concurrency
    )
    handler = conversion.ConversionHandler(
        database,
        staging_store.MongoStagingStore(database, config.staging_retention_seconds),
        service.GuidanceService(s3_client=s3_client),
        search_service.SearchServiceIndex(config.search_api_base_url),
        s3_client=s3_client,
    )
    working = consumer.Consumer(
        queue, handler, concurrency=config.conversions_concurrency
    )
    working.start()
    application.state.queue_consumer = working
    application.state.conversion_submitter = conversion.QueueSubmitter(queue)
    return working


app = fastapi.FastAPI(lifespan=lifespan, title="RPA AI Guidance Hub API")
app.add_exception_handler(mongo_timeouts.MongoTimeoutError, mongo_timeouts.handle)

app.add_middleware(tracing.TraceIdMiddleware)

_known_caller = auth_service.allow_all_known()

# Puts the bearer scheme (and a `security` entry per operation) into the generated
# OpenAPI document for the routes it guards. It enforces nothing: `auto_error=False`
# makes it return None when the header is absent, and `_require_auth_if_enabled`
# does the checking and logging itself.
_bearer_scheme = fastapi.security.HTTPBearer(auto_error=False)


async def _require_auth_if_enabled(request: fastapi.Request) -> None:
    """
    Guard a route when `USE_AUTH` is on.

    Decided per request rather than when this module is imported, so importing the
    app (the OpenAPI export, tooling) never needs a valid configuration.
    """
    if app_config.get_config().use_auth:
        await _known_caller(request)


protected_routes = fastapi.APIRouter(
    dependencies=[
        fastapi.Depends(_bearer_scheme),
        fastapi.Depends(_require_auth_if_enabled),
    ]
)

protected_routes.include_router(reference_router.router)
protected_routes.include_router(review_router.router)
protected_routes.include_router(guidance_router.router)
# Before staging's, which would take "batches" for a file's id.
protected_routes.include_router(batches_router.router)
protected_routes.include_router(staging_router.router)
protected_routes.include_router(users_router.router)
protected_routes.include_router(preferences_router.router)
protected_routes.include_router(search_router.router)
protected_routes.include_router(search_router.titles_router)
protected_routes.include_router(admin_router.router)

app.include_router(health_router.router)
app.include_router(staging_router.callback_router)
app.include_router(batches_router.callback_router)
app.include_router(protected_routes)

_generated_openapi = app.openapi


def openapi_schema(*, auth: bool) -> dict[str, Any]:
    """
    The OpenAPI document, describing authentication only if `auth` is true.

    The bearer scheme is declared on the guarded routes whenever the schema is
    generated, but whether those routes enforce it depends on `USE_AUTH`. A
    document claiming a token is needed would mislead anyone running with auth
    off, so it is stripped out in that case. The committed `docs/openapi.json`
    is built with `auth=True`, matching a deployed service.
    """
    documented = _generated_openapi()
    if auth:
        return documented

    schema = copy.deepcopy(documented)
    schema.get("components", {}).pop("securitySchemes", None)
    for operations in schema["paths"].values():
        for operation in operations.values():
            if isinstance(operation, dict):
                operation.pop("security", None)
    return schema


# Read per call rather than at import, so importing the app never needs config.
app.openapi = lambda: openapi_schema(  # type: ignore[method-assign]
    auth=app_config.get_config().use_auth
)


def main() -> None:  # pragma: no cover
    log_utils.install_excepthooks()
    # Before config is read, so a config failure is logged in the right format.
    log_utils.configure_logging()
    config = app_config.get_config()

    if config.http_proxy:
        os.environ["HTTP_PROXY"] = str(config.http_proxy)
        os.environ["HTTPS_PROXY"] = str(config.http_proxy)
    else:
        os.environ.pop("HTTP_PROXY", None)
        os.environ.pop("HTTPS_PROXY", None)

    uvicorn.run(
        "app.entrypoints.fastapi:app",
        host=config.host,
        port=config.port,
        log_config=config.log_config,
        reload=config.python_env == "development",
    )


if __name__ == "__main__":  # pragma: no cover
    main()
