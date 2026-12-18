"""Web identity tokens, against a stub of STS.

The stub checks each request against boto3's own description of STS, and fails one
that no answer was lined up for.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
from unittest import mock

import boto3
import httpx2
import pytest
from botocore import stub

from app import config
from app.common import web_identity

OPERATION = "get_web_identity_token"
SEARCH = "rpa_ai_guidance_hub_search"
OTHER = "another_service"
LOGGER = web_identity.__name__


@pytest.fixture
def sts():
    client = boto3.client(
        "sts",
        region_name="eu-west-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106 - the stub takes any credentials
    )

    with stub.Stubber(client) as stubber:
        yield stubber


def _issues(
    sts: stub.Stubber, token: str, *, audience: str = SEARCH, lasting: int = 300
) -> None:
    """Line up a token that expires `lasting` seconds from now."""
    sts.add_response(
        OPERATION,
        {
            "WebIdentityToken": token,
            "Expiration": dt.datetime.now(dt.UTC) + dt.timedelta(seconds=lasting),
        },
        {"Audience": [audience], "SigningAlgorithm": "RS256", "DurationSeconds": 300},
    )


def _provider(client) -> web_identity.WebIdentityTokenProvider:
    return web_identity.WebIdentityTokenProvider(
        client,
        duration=dt.timedelta(seconds=300),
        early_refresh=dt.timedelta(seconds=60),
    )


class _SlowSts:
    """STS that answers only once it is let."""

    def __init__(self) -> None:
        self.asked = 0
        self.may_answer = threading.Event()

    def get_web_identity_token(self, **_request) -> dict:
        self.asked += 1
        self.may_answer.wait(timeout=5)

        return {
            "WebIdentityToken": "shared",
            "Expiration": dt.datetime.now(dt.UTC) + dt.timedelta(seconds=300),
        }


class TestToken:
    async def test_is_reused_until_it_is_soon_to_expire(self, sts):
        _issues(sts, "first", lasting=90)
        provider = _provider(sts.client)

        assert await provider.token(SEARCH) == "first"
        assert await provider.token(SEARCH) == "first"

    async def test_is_replaced_shortly_before_it_expires(self, sts):
        _issues(sts, "first", lasting=30)
        _issues(sts, "second")
        provider = _provider(sts.client)

        assert await provider.token(SEARCH) == "first"
        assert await provider.token(SEARCH) == "second"

    async def test_is_never_shared_between_audiences(self, sts):
        _issues(sts, "for search")
        _issues(sts, "for another", audience=OTHER)
        provider = _provider(sts.client)

        assert await provider.token(SEARCH) == "for search"
        assert await provider.token(OTHER) == "for another"
        assert await provider.token(SEARCH) == "for search"

    async def test_lasts_as_long_as_was_asked_when_sts_does_not_say(self, sts):
        sts.add_response(OPERATION, {"WebIdentityToken": "first"})
        provider = _provider(sts.client)

        assert await provider.token(SEARCH) == "first"
        assert await provider.token(SEARCH) == "first"

    async def test_is_asked_for_once_by_callers_at_the_same_time(self):
        slow = _SlowSts()
        provider = _provider(slow)
        callers = [asyncio.create_task(provider.token(SEARCH)) for _ in range(5)]

        await asyncio.sleep(0)
        slow.may_answer.set()

        assert await asyncio.gather(*callers) == ["shared"] * 5
        assert slow.asked == 1

    async def test_still_reaches_the_others_when_one_caller_gives_up(self):
        slow = _SlowSts()
        provider = _provider(slow)
        leaving = asyncio.create_task(provider.token(SEARCH))
        staying = asyncio.create_task(provider.token(SEARCH))

        await asyncio.sleep(0)

        leaving.cancel()
        await asyncio.wait([leaving])
        slow.may_answer.set()

        assert leaving.cancelled()
        assert await staying == "shared"
        assert slow.asked == 1

    async def test_is_asked_for_again_after_sts_refuses(self, sts, caplog):
        sts.add_client_error(OPERATION, "AccessDenied", "not allowed")
        _issues(sts, "recovered")
        provider = _provider(sts.client)

        with pytest.raises(web_identity.WebIdentityTokenError, match="not allowed"):
            await provider.token(SEARCH)

        assert [
            record.levelname for record in caplog.records if record.name == LOGGER
        ].count("ERROR") == 1
        assert await provider.token(SEARCH) == "recovered"

    async def test_fails_when_sts_answers_without_one(self, sts):
        sts.add_response(OPERATION, {})
        provider = _provider(sts.client)

        with pytest.raises(web_identity.WebIdentityTokenError, match="without"):
            await provider.token(SEARCH)

    async def test_is_never_logged(self, sts, caplog):
        _issues(sts, "a-secret-token")
        provider = _provider(sts.client)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await provider.token(SEARCH)

        assert SEARCH in caplog.text
        assert "a-secret-token" not in caplog.text


class TestWebIdentityAuth:
    async def test_sends_the_token_as_a_bearer_token(self, sts):
        _issues(sts, "the-token")
        asked: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            asked.append(request)
            return httpx2.Response(200)

        async with httpx2.AsyncClient(
            auth=web_identity.WebIdentityAuth(_provider(sts.client), SEARCH),
            transport=httpx2.MockTransport(handler),
        ) as client:
            await client.get("http://search.test")

        assert asked[0].headers["Authorization"] == "Bearer the-token"


class TestGetProvider:
    def test_is_made_once_with_short_timeouts(self, monkeypatch):
        monkeypatch.setattr(web_identity, "_provider", None)

        settings = config.get_config().model_copy(
            update={"floci_endpoint_url": None, "aws_region": "eu-west-2"}
        )
        monkeypatch.setattr(config, "get_config", lambda: settings)

        making_a_client = mock.MagicMock()
        monkeypatch.setattr(boto3, "client", making_a_client)

        first = web_identity.get_provider()
        second = web_identity.get_provider()

        assert first is second
        making_a_client.assert_called_once_with(
            "sts", endpoint_url=None, region_name="eu-west-2", config=mock.ANY
        )

        client_config = making_a_client.call_args.kwargs["config"]
        assert client_config.connect_timeout == 2.5  # noqa: PLR2004
        assert client_config.read_timeout == 2.5  # noqa: PLR2004
