from logging import getLogger

import fastapi
import pymongo

from app import config as app_config
from app.common import tls
from app.guidance.documents.staging import store

logger = getLogger(__name__)

client: pymongo.AsyncMongoClient | None = None
db: pymongo.asynchronous.database.AsyncDatabase | None = None

# Connection-level guard, independent of the per-operation timeouts in
# `app.common.mongo_timeouts`. These bound *establishing* a connection / *selecting*
# a server, so a wedged cluster fails fast instead of hanging the request. 3s each.
SERVER_SELECTION_TIMEOUT_MS = 3000
CONNECT_TIMEOUT_MS = 3000


async def get_mongo_client() -> pymongo.AsyncMongoClient:
    global client
    if client is None:
        config = app_config.get_config()
        cert = tls.custom_ca_certs.get(config.mongo_truststore)
        if cert:
            logger.info(
                "Creating MongoDB client with custom TLS cert %s",
                config.mongo_truststore,
            )
            client = pymongo.AsyncMongoClient(
                config.mongo_uri,
                tlsCAFile=cert,
                uuidRepresentation="standard",
                serverSelectionTimeoutMS=SERVER_SELECTION_TIMEOUT_MS,
                connectTimeoutMS=CONNECT_TIMEOUT_MS,
            )
        else:
            logger.info("Creating MongoDB client")
            client = pymongo.AsyncMongoClient(
                config.mongo_uri,
                uuidRepresentation="standard",
                serverSelectionTimeoutMS=SERVER_SELECTION_TIMEOUT_MS,
                connectTimeoutMS=CONNECT_TIMEOUT_MS,
            )

        logger.info("Testing MongoDB connection")
        await check_connection(client)
    return client


async def get_db(
    client: pymongo.AsyncMongoClient = fastapi.Depends(get_mongo_client),
) -> pymongo.asynchronous.database.AsyncDatabase:
    global db
    if db is None:
        db = client.get_database(app_config.get_config().mongo_database)

        await _ensure_indexes(db)
    return db


async def check_connection(client: pymongo.AsyncMongoClient) -> None:
    database = await get_db(client)
    response = await database.command("ping")
    logger.info("MongoDB PING ok=%s", response.get("ok"))


async def _ensure_indexes(db: pymongo.asynchronous.database.AsyncDatabase) -> None:
    retention_seconds = app_config.get_config().staging_retention_seconds
    await store.MongoStagingStore(db, retention_seconds).ensure_indexes()
