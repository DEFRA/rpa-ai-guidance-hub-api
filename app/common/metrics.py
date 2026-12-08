"""CloudWatch metrics for CDP, in the Embedded Metric Format.

The same calls as the UI's `@defra/cdp-metrics`: `counter`, `millis`, `gauge` and
`timer`, each with optional dimensions. An entry point calls `configure` once;
until then, and when it is off, every call does nothing. Sending never raises.

Dimensions must have few values: never a term, user, guide, file or session id.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Mapping
from concurrent import futures

from aws_embedded_metrics import storage_resolution
from aws_embedded_metrics.logger import metrics_logger_factory

logger = logging.getLogger(__name__)

# CloudWatch units.
COUNT = "Count"
MILLISECONDS = "Milliseconds"
NONE = "None"

_enabled = False

# Sends run on a thread of their own, not the pool `asyncio.to_thread` shares with
# S3 and SQS calls. The library sends over one socket with no timeout, so an agent
# that stops reading would hold every send's thread; it holds only this one.
_sender = futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="metrics")


def configure(*, enabled: bool) -> None:
    """Turn sending on or off; only entry points call this."""
    global _enabled  # noqa: PLW0603

    _enabled = enabled


async def counter(
    name: str, value: float = 1, dimensions: Mapping[str, str] | None = None
) -> None:
    """Count `value` occurrences of `name`."""
    await _emit(name, value, COUNT, dimensions)


async def millis(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    """Record a duration of `value` milliseconds."""
    await _emit(name, value, MILLISECONDS, dimensions)


async def gauge(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    """Record `value` as it is now, with no unit."""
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
    """Send one metric with only the given dimensions, not the library's defaults."""
    if not _enabled:
        return

    try:
        metrics_logger = metrics_logger_factory.create_metrics_logger()

        metrics_logger.set_dimensions(dict(dimensions or {}))
        metrics_logger.put_metric(
            name, value, unit, storage_resolution.StorageResolution.STANDARD
        )

        await asyncio.get_running_loop().run_in_executor(
            _sender, metrics_logger.flush_sync
        )
    except Exception:
        logger.warning("Could not send metric %s", name, exc_info=True)
