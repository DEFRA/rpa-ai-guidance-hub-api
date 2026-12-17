"""Web identity tokens from AWS STS (`GetWebIdentityToken`), which say who this
service is: STS signs each one, and its subject is the role the service runs as.

Each audience has its own cached token, so a token issued for one service is never
presented to another.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import TYPE_CHECKING, Any

import boto3
import botocore.config
import botocore.exceptions
import httpx2

from app import config as app_config

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

logger = logging.getLogger(__name__)

# The services that verify the tokens accept only this one.
_SIGNING_ALGORITHM = "RS256"

# A request may wait for a token, so these are as short as `common.s3`'s.
_TIMEOUT_SECONDS = 2.5
_ATTEMPTS = 2


class WebIdentityTokenError(Exception):
    """STS did not issue a token."""


class WebIdentityTokenProvider:
    def __init__(
        self, sts_client: Any, *, duration: dt.timedelta, early_refresh: dt.timedelta
    ) -> None:
        """
        Args:
            sts_client: The boto3 STS client to ask.
            duration: How long each token is asked to last.
            early_refresh: How long before it expires a token is replaced.
        """
        self._client = sts_client
        self._duration = duration
        self._early_refresh = early_refresh
        self._tokens: dict[str, _CachedToken] = {}

    async def token(self, audience: str) -> str:
        """A token for `audience`, the service it will be presented to.

        Raises:
            WebIdentityTokenError: if STS does not issue one.
        """
        if audience not in self._tokens:
            self._tokens[audience] = _CachedToken(
                lambda: self._issued(audience), self._early_refresh
            )

        return await self._tokens[audience].current()

    async def _issued(self, audience: str) -> tuple[str, dt.datetime]:
        """A new token, and when it expires."""
        logger.info("Getting a web identity token for %s", audience)

        asked_at = dt.datetime.now(dt.UTC)

        try:
            answer = await asyncio.to_thread(
                self._client.get_web_identity_token,
                Audience=[audience],
                SigningAlgorithm=_SIGNING_ALGORITHM,
                DurationSeconds=int(self._duration.total_seconds()),
            )
        except (
            botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError,
        ) as error:
            message = f"STS issued no web identity token for {audience}: {error}"
            logger.error(message)

            raise WebIdentityTokenError(message) from error

        token = answer.get("WebIdentityToken")

        if not token:
            message = f"STS answered without a web identity token for {audience}"
            logger.error(message)

            raise WebIdentityTokenError(message)

        return token, answer.get("Expiration") or asked_at + self._duration


class _CachedToken:
    """The token for one audience."""

    def __init__(
        self,
        issue: Callable[[], Awaitable[tuple[str, dt.datetime]]],
        early_refresh: dt.timedelta,
    ) -> None:
        self._issue = issue
        self._early_refresh = early_refresh
        self._token: str | None = None
        self._expires_at = dt.datetime.min.replace(tzinfo=dt.UTC)
        self._refresh: asyncio.Task[str] | None = None

    async def current(self) -> str:
        """The cached token, or a new one if it is missing or soon to expire."""
        if (
            self._token
            and dt.datetime.now(dt.UTC) + self._early_refresh < self._expires_at
        ):
            return self._token

        if self._refresh is None:
            self._refresh = asyncio.create_task(self._refreshed())
            self._refresh.add_done_callback(self._refresh_ended)

        # Shielded, so that a caller who gives up does not end it for the others.
        return await asyncio.shield(self._refresh)

    async def _refreshed(self) -> str:
        self._token, self._expires_at = await self._issue()

        return self._token

    def _refresh_ended(self, _: asyncio.Task[str]) -> None:
        self._refresh = None


class WebIdentityAuth(httpx2.Auth):
    """Sends a web identity token for `audience` with each request."""

    def __init__(self, provider: WebIdentityTokenProvider, audience: str) -> None:
        self._provider = provider
        self._audience = audience

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = await self._provider.token(self._audience)
        request.headers["Authorization"] = f"Bearer {token}"

        yield request


_provider: WebIdentityTokenProvider | None = None


def get_provider() -> WebIdentityTokenProvider:
    """The provider every client shares, and so its cached tokens."""
    global _provider

    if _provider is None:
        config = app_config.get_config()

        sts_client = boto3.client(
            "sts",
            endpoint_url=config.floci_endpoint_url,
            region_name=config.aws_region,
            config=botocore.config.Config(
                connect_timeout=_TIMEOUT_SECONDS,
                read_timeout=_TIMEOUT_SECONDS,
                retries={"total_max_attempts": _ATTEMPTS, "mode": "standard"},
            ),
        )

        _provider = WebIdentityTokenProvider(
            sts_client,
            duration=dt.timedelta(seconds=config.web_identity_token_duration_seconds),
            early_refresh=dt.timedelta(
                milliseconds=config.web_identity_token_early_refresh_ms
            ),
        )

    return _provider
