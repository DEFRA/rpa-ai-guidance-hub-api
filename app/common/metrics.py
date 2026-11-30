"""CloudWatch metrics in the Embedded Metric Format, with the same calls as
`@defra/cdp-metrics`. Never raises, and is gated by ``ENABLE_METRICS``.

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

COUNT = "Count"
MILLISECONDS = "Milliseconds"
NONE = "None"


async def counter(
    name: str, value: float = 1, dimensions: Mapping[str, str] | None = None
) -> None:
    await _emit(name, value, COUNT, dimensions)


async def millis(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    await _emit(name, value, MILLISECONDS, dimensions)


async def gauge(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    await _emit(name, value, NONE, dimensions)


@contextlib.asynccontextmanager
async def timer(
    name: str, dimensions: Mapping[str, str] | None = None
) -> AsyncIterator[None]:
    started = time.perf_counter()

    try:
        yield
    finally:
        await millis(name, (time.perf_counter() - started) * 1000, dimensions)


async def _emit(
    name: str, value: float, unit: str, dimensions: Mapping[str, str] | None
) -> None:
    if not config.get_config().enable_metrics:
        return

    try:
        metrics_logger = metrics_logger_factory.create_metrics_logger()
        # Replaces the library's default dimensions, as `@defra/cdp-metrics` does.
        metrics_logger.set_dimensions(dict(dimensions or {}))
        metrics_logger.put_metric(
            name, value, unit, storage_resolution.StorageResolution.STANDARD
        )
        # Flushing can write to a socket, so keep it off the event loop.
        await asyncio.to_thread(metrics_logger.flush_sync)
    except Exception:
        logger.warning("Could not send metric %s", name, exc_info=True)
