"""CloudWatch metrics in the Embedded Metric Format, with the same calls as
`@defra/cdp-metrics`. Never raises or waits on sending, and is gated by
``ENABLE_METRICS``.

Each metric is queued for one background thread to send, so a slow or stuck CloudWatch
agent cannot hold up a request, a queue message or the threads ``asyncio.to_thread``
shares with the rest of the API. While the queue is full, metrics are dropped.

Dimensions must have few values: never a term, user, guide, file or session id.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
from typing import TYPE_CHECKING

from aws_embedded_metrics import storage_resolution
from aws_embedded_metrics.logger import metrics_logger_factory

from app import config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from aws_embedded_metrics.logger import metrics_logger as emf_logger

logger = logging.getLogger(__name__)

COUNT = "Count"
MILLISECONDS = "Milliseconds"
NONE = "None"

_BACKLOG = 1000

_pending: queue.Queue[tuple[str, emf_logger.MetricsLogger]] = queue.Queue(
    maxsize=_BACKLOG
)
_sender: threading.Thread | None = None
_sender_lock = threading.Lock()


async def counter(
    name: str, value: float = 1, dimensions: Mapping[str, str] | None = None
) -> None:
    _emit(name, value, COUNT, dimensions)


async def millis(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    _emit(name, value, MILLISECONDS, dimensions)


async def gauge(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    _emit(name, value, NONE, dimensions)


@contextlib.asynccontextmanager
async def timer(
    name: str, dimensions: Mapping[str, str] | None = None
) -> AsyncIterator[None]:
    started = time.perf_counter()

    try:
        yield
    finally:
        await millis(name, (time.perf_counter() - started) * 1000, dimensions)


def _emit(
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
    except Exception:
        logger.warning("Could not send metric %s", name, exc_info=True)
        return

    _start_sender()

    try:
        _pending.put_nowait((name, metrics_logger))
    except queue.Full:
        logger.warning("Dropped metric %s: too many waiting to be sent", name)


def _start_sender() -> None:
    global _sender  # noqa: PLW0603 - one sender for the process, started on first use

    with _sender_lock:
        if _sender is None:
            # A daemon, so a send stuck on the agent cannot hold up the process exiting.
            _sender = threading.Thread(
                target=_send_forever, name="metrics-sender", daemon=True
            )
            _sender.start()


def _send_forever() -> None:
    while True:
        name, metrics_logger = _pending.get()

        try:
            metrics_logger.flush_sync()
        except Exception:
            logger.warning("Could not send metric %s", name, exc_info=True)
        finally:
            _pending.task_done()
