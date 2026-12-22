import logging

import pytest

from app import config as app_config
from app.common import mongo
from app.guidance.documents.staging import store


@pytest.fixture(autouse=True)
def reset_mongo_client():
    original_client = mongo.client
    original_db = mongo.db
    mongo.client = None
    mongo.db = None
    yield
    mongo.client = original_client
    mongo.db = original_db


async def test_get_mongo_client_initialization(mocker):
    mock_client_cls = mocker.patch("app.common.mongo.pymongo.AsyncMongoClient")
    mock_instance = mock_client_cls.return_value

    mock_db = mocker.MagicMock()
    mock_instance.get_database.return_value = mock_db
    mock_db.command = mocker.AsyncMock(return_value={"ok": 1})
    mock_db[store.COLLECTION_NAME].create_index = mocker.AsyncMock()

    client = await mongo.get_mongo_client()

    assert client == mock_instance
    mock_client_cls.assert_called_once_with(
        app_config.get_config().mongo_uri,
        uuidRepresentation="standard",
        serverSelectionTimeoutMS=mongo.SERVER_SELECTION_TIMEOUT_MS,
        connectTimeoutMS=mongo.CONNECT_TIMEOUT_MS,
    )
    mock_db.command.assert_awaited_once_with("ping")


async def test_get_mongo_client_with_custom_tls(mocker):
    mock_config = mocker.Mock()
    mock_config.mongo_truststore = "custom-cert-key"
    mock_config.mongo_uri = "mongodb://localhost:27017"
    mock_config.mongo_database = "rpa-ai-guidance-hub-api"

    mocker.patch("app.config.get_config", return_value=mock_config)

    mocker.patch.dict(
        "app.common.tls.custom_ca_certs", {"custom-cert-key": "/path/to/cert.pem"}
    )

    mock_client_cls = mocker.patch("app.common.mongo.pymongo.AsyncMongoClient")
    mock_instance = mock_client_cls.return_value
    mock_db = mocker.MagicMock()
    mock_instance.get_database.return_value = mock_db
    mock_db.command = mocker.AsyncMock(return_value={"ok": 1})
    mock_db[store.COLLECTION_NAME].create_index = mocker.AsyncMock()

    await mongo.get_mongo_client()

    mock_client_cls.assert_called_once_with(
        "mongodb://localhost:27017",
        tlsCAFile="/path/to/cert.pem",
        uuidRepresentation="standard",
        serverSelectionTimeoutMS=mongo.SERVER_SELECTION_TIMEOUT_MS,
        connectTimeoutMS=mongo.CONNECT_TIMEOUT_MS,
    )


async def test_get_mongo_client_returns_existing(mocker, monkeypatch):
    existing_client = mocker.Mock()
    monkeypatch.setattr(mongo, "client", existing_client)

    mock_client_cls = mocker.patch("app.common.mongo.pymongo.AsyncMongoClient")

    result = await mongo.get_mongo_client()

    assert result == existing_client
    mock_client_cls.assert_not_called()


async def test_get_db(mocker):
    mock_client = mocker.MagicMock()
    mock_db = mocker.MagicMock()
    mock_db[store.COLLECTION_NAME].create_index = mocker.AsyncMock()
    mock_client.get_database.return_value = mock_db

    result = await mongo.get_db(mock_client)
    assert result == mock_db
    mock_client.get_database.assert_called_once_with(
        app_config.get_config().mongo_database
    )

    result2 = await mongo.get_db(mock_client)
    assert result2 == mock_db
    assert mock_client.get_database.call_count == 1


@pytest.mark.parametrize(
    ("uri", "hosts"),
    [
        ("mongodb://localhost:27017", "localhost"),
        ("mongodb://user:secret@db.example:27017/admin?w=majority", "db.example"),
        ("mongodb+srv://user:secret@cluster.example/?tls=true", "cluster.example"),
        ("mongodb+srv://cluster.example", "cluster.example"),
        (
            "mongodb://user:secret@a.example:27017,b.example:27018,c.example/?w=1",
            "a.example, b.example, c.example",
        ),
        ("mongodb://user:p%40ss%2Fword@db.example/", "db.example"),
        ("mongodb://user:secret@db.example?authSource=admin", "db.example"),
        ("mongodb://user:secret@[::1]:27017/", "[::1]"),
        ("db.example:27017", "db.example"),
        (None, "localhost"),
    ],
)
def test_loggable_hosts(uri, hosts):
    assert mongo._loggable_hosts(uri) == hosts


@pytest.mark.parametrize("password", ["se/cret", "se?cret", "se#cret", "p@ss/cret"])
def test_loggable_hosts_gives_up_on_an_unescaped_password(password):
    uri = f"mongodb://user:{password}@db.example/"

    assert mongo._loggable_hosts(uri) == "unknown host"


async def test_connecting_logs_only_the_hosts_and_the_ping_ok(mocker, caplog):
    mock_config = mocker.Mock()
    mock_config.mongo_uri = (
        "mongodb://some-user:secret@a.example:27017,b.example/?authSource=some-source"
    )
    mocker.patch("app.config.get_config", return_value=mock_config)

    mock_client_cls = mocker.patch("app.common.mongo.pymongo.AsyncMongoClient")
    mock_db = mocker.MagicMock()
    mock_client_cls.return_value.get_database.return_value = mock_db
    mock_db.command = mocker.AsyncMock(
        return_value={"ok": 1.0, "$clusterTime": "cluster-detail"}
    )
    mock_db[store.COLLECTION_NAME].create_index = mocker.AsyncMock()

    with caplog.at_level(logging.INFO):
        await mongo.get_mongo_client()

    assert "Testing MongoDB connection to a.example, b.example" in caplog.messages
    assert "MongoDB PING ok=1.0" in caplog.messages

    for private in ("some-user", "secret", "some-source", "cluster-detail"):
        assert private not in caplog.text
