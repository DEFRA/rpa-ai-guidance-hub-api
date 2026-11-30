"""CloudWatch metrics for CDP, written in the Embedded Metric Format (EMF).

The same calls as `@defra/cdp-metrics`, which the UI uses: `counter`, `millis`, `gauge`
and `timer`, each with optional dimensions, so the services' metrics take the same
shape in Grafana. Each metric is sent on its own as soon as it is made.

Emitting is gated by ``ENABLE_METRICS`` and never raises: a metric that cannot be sent
is logged and dropped, as no request should fail for want of one. Where metrics go is
the library's ``AWS_EMF_*`` environment, which CDP sets: ``AWS_EMF_ENVIRONMENT=local``
writes them to stdout; otherwise they go to the CloudWatch agent over TCP.

Dimensions must have few values: never a term, user, guide, file or session id.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from aws_embedded_metrics import storage_resolution
from aws_embedded_metrics.logger import metrics_logger_factory

from app import config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

logger = logging.getLogger(__name__)

# CloudWatch units.
COUNT = "Count"
MILLISECONDS = "Milliseconds"
NONE = "None"


async def counter(
    name: str, value: float = 1, dimensions: Mapping[str, str] | None = None
) -> None:
    """Count ``value`` occurrences of ``name``."""
    await _emit(name, value, COUNT, dimensions)


async def millis(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    """Record a duration of ``value`` milliseconds."""
    await _emit(name, value, MILLISECONDS, dimensions)


async def gauge(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    """Record ``value`` as it is now, with no unit."""
    await _emit(name, value, NONE, dimensions)


@contextlib.asynccontextmanager
async def timer(
    name: str, dimensions: Mapping[str, str] | None = None
) -> AsyncIterator[None]:
    """Time the block in milliseconds, whether it finishes or raises."""
    started = time.perf_counter()
    try:
        yield
    finally:
        await millis(name, (time.perf_counter() - started) * 1000, dimensions)


async def _emit(
    name: str, value: float, unit: str, dimensions: Mapping[str, str] | None
) -> None:
    """Send one metric, unless metrics are off.

    The given dimensions replace the library's defaults (log group, service name and
    type), as `@defra/cdp-metrics` does. Flushing writes to a socket when the agent is
    used, so it runs in a worker thread rather than holding up the event loop.
    """
    if not config.get_config().enable_metrics:
        return
    try:
        metrics_logger = metrics_logger_factory.create_metrics_logger()
        metrics_logger.set_dimensions(dict(dimensions or {}))
        metrics_logger.put_metric(
            name, value, unit, storage_resolution.StorageResolution.STANDARD
        )
        await asyncio.to_thread(metrics_logger.flush_sync)
    except Exception:
        logger.warning("Could not send metric %s", name, exc_info=True)
