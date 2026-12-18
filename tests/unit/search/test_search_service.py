"""Searching with a web identity token that floci issued, checked as the search
service checks one: its signature, issuer, audience, expiry and subject.

`tests/unit/common/test_web_identity.py` covers caching and failures, against a stub.
"""

from __future__ import annotations

import dataclasses
import json
import urllib.parse

import boto3
import httpx2
import jwt
import pytest

from app import config
from app.common import http_client, web_identity
from app.guidance import ids
from app.search import search_service

REGION = "eu-west-2"
ROLE = "rpa-ai-guidance-hub-api"
ROLE_ARN = f"arn:aws:iam::000000000000:role/{ROLE}"
SEARCH = "rpa_ai_guidance_hub_search"

_TRUSTS_ANYONE = json.dumps(
    {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Principal": {"AWS": "*"}, "Action": "sts:AssumeRole"}
        ],
    }
)


@dataclasses.dataclass(frozen=True)
class _Issuer:
    url: str
    jwks_uri: str


def _client(service: str, endpoint: str):
    return boto3.client(
        service,
        endpoint_url=endpoint,
        region_name=REGION,
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106 - floci takes any credentials
    )


@pytest.fixture(scope="module")
def issuer(floci_endpoint: str) -> _Issuer:
    """The account's token issuer, which AWS has switched off until it is enabled."""
    url = _client("iam", floci_endpoint).enable_outbound_web_identity_federation()[
        "IssuerIdentifier"
    ]
    issuer_id = urllib.parse.urlparse(url).netloc.split(".")[0]

    # The issuer's own address is AWS's, so floci serves its keys from a route.
    return _Issuer(
        url,
        f"{floci_endpoint}/_floci/sts/web-identity/{issuer_id}/.well-known/jwks.json",
    )


@pytest.fixture(scope="module")
def role_credentials(floci_endpoint: str) -> dict[str, str]:
    """What the API's role gives it, as CDP runs it."""
    _client("iam", floci_endpoint).create_role(
        RoleName=ROLE, AssumeRolePolicyDocument=_TRUSTS_ANYONE
    )

    return _client("sts", floci_endpoint).assume_role(
        RoleArn=ROLE_ARN, RoleSessionName="task"
    )["Credentials"]


@pytest.fixture
def running_as_the_api(monkeypatch, floci_endpoint, role_credentials) -> None:
    """The app's own provider, against floci, with the role's credentials in the
    environment."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", role_credentials["AccessKeyId"])
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", role_credentials["SecretAccessKey"])
    monkeypatch.setenv("AWS_SESSION_TOKEN", role_credentials["SessionToken"])

    # boto3 keeps the credentials it first finds, and the provider its client.
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    monkeypatch.setattr(web_identity, "_provider", None)

    settings = config.get_config().model_copy(
        update={
            "floci_endpoint_url": floci_endpoint,
            "aws_region": REGION,
            "search_api_auth": config.SearchApiAuth.WEB_IDENTITY,
            "search_api_audience": SEARCH,
        }
    )
    monkeypatch.setattr(config, "get_config", lambda: settings)


@pytest.fixture
def asked(monkeypatch) -> list[httpx2.Request]:
    """The requests the search service is sent. It has no guide, so answers 404."""
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)

        return httpx2.Response(404)

    def client(*, auth: httpx2.Auth | None = None) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(auth=auth, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(http_client, "create_async_client", client)

    return requests


@pytest.mark.usefixtures("running_as_the_api")
class TestAuthenticatingToTheSearchService:
    async def test_a_search_carries_a_token_the_search_service_accepts(
        self, issuer, asked
    ):
        searching = search_service.SearchServiceGuideSearch("http://search.test")

        await searching.in_guide(ids.new_document_id(), "pay")

        scheme, _, token = asked[0].headers["Authorization"].partition(" ")
        signing_key = jwt.PyJWKClient(issuer.jwks_uri).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=issuer.url,
            audience=SEARCH,
            options={"require": ["exp"]},
        )

        assert scheme == "Bearer"
        assert claims["sub"] == ROLE_ARN

    @pytest.mark.usefixtures("issuer")
    async def test_searches_share_one_token_until_it_is_soon_to_expire(self, asked):
        searching = search_service.SearchServiceGuideSearch("http://search.test")

        await searching.in_guide(ids.new_document_id(), "pay")
        await searching.in_guide(ids.new_document_id(), "claim")

        first, second = [request.headers["Authorization"] for request in asked]
        assert first == second
