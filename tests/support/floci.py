"""Testcontainers support for S3, SQS and STS tests against floci, a mocked AWS.

moto imitates S3 in memory, and is what the store is tested against: it is fast and
needs nothing running. floci is the AWS emulator the local stack runs, and it has
disagreed with moto before (ranged reads failing a checksum, found only in floci).
So a handful of store tests also run against floci over real HTTP, started here the
way `tests.support.mongo` starts MongoDB: one container for the whole session, in CI
as on a laptop. Unlike Mongo, it is still an imitation of AWS, so these tests check
our store and leave the emulator's own behaviour alone.

The image is the one both compose files pin, so the tests and the local stack run
the same floci.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.exceptions import BotoCoreError, ClientError
from testcontainers.core.container import DockerContainer

FLOCI_IMAGE = (
    "floci/floci@sha256:"
    "37d3f5ecd1b47105303d609a7aa51a41a0514e0805fc5ff384733a8c2cf9e70a"  # 2.7.0-compat
)
_PORT = 4566
_READY_WITHIN_SECONDS = 60


def _client(endpoint_url: str) -> Any:
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name="eu-west-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106 - floci takes any credentials
    )


@pytest.fixture(scope="session")
def floci_endpoint() -> Iterator[str]:
    """A running floci for the session, answered as its endpoint URL."""
    with DockerContainer(FLOCI_IMAGE).with_exposed_ports(_PORT) as container:
        endpoint = (
            f"http://{container.get_container_host_ip()}:"
            f"{container.get_exposed_port(_PORT)}"
        )
        deadline = time.monotonic() + _READY_WITHIN_SECONDS
        while True:
            try:
                _client(endpoint).list_buckets()
                break
            except BotoCoreError, ClientError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        yield endpoint


@pytest.fixture
def floci_s3(floci_endpoint: str) -> Iterator[tuple[Any, str]]:
    """A client against floci, and a bucket of the test's own, emptied after."""
    client = _client(floci_endpoint)
    bucket = f"test-{uuid.uuid4()}"
    client.create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"}
    )
    yield client, bucket
    listing = client.list_objects_v2(Bucket=bucket)
    for stored in listing.get("Contents", []):
        client.delete_object(Bucket=bucket, Key=stored["Key"])
    client.delete_bucket(Bucket=bucket)
