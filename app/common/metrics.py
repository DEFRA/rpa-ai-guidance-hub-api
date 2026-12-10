"""CloudWatch metrics for CDP, in the Embedded Metric Format.

The same calls as the UI's `@defra/cdp-metrics`: `counter`, `millis`, `gauge` and
`timer`, each with optional dimensions. An entry point calls `configure` once;
until then, and when it is off, every call does nothing. Sending never raises.

Like the UI, no caller waits for a metric to be sent: each call queues it and returns.
As the app stops, `drain` gives what is still queued a bounded time to be sent.

Dimensions must have few values: never a term, user, guide, file or session id.
"""

import contextlib
import logging
import queue
import threading
import time
from collections.abc import Iterator, Mapping

from aws_embedded_metrics import storage_resolution
from aws_embedded_metrics.logger import metrics_logger, metrics_logger_factory

logger = logging.getLogger(__name__)

# CloudWatch units.
COUNT = "Count"
MILLISECONDS = "Milliseconds"
NONE = "None"

# Metrics waiting to be sent, past which more are dropped.
PENDING_LIMIT = 1000
# How often a run of dropped metrics is logged.
_DROPPED_WARNING_SECONDS = 60
# How long stopping waits for queued metrics, well inside uvicorn's graceful shutdown.
DRAIN_SECONDS = 2

_enabled = False


class _Sender:
    """Sends queued metrics on a daemon thread of its own.

    The library sends over one socket with no timeout, so an agent that stops reading
    holds that thread. Then the queue fills, later metrics are dropped, and nothing
    else waits: not the callers, nor the threads shared with S3 and SQS calls.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._pending: queue.Queue[tuple[str, metrics_logger.MetricsLogger]] = (
            queue.Queue(maxsize=limit)
        )
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._dropped_warned_at: float | None = None

    def send(self, name: str, emf_logger: metrics_logger.MetricsLogger) -> None:
        self._start()

        try:
            self._pending.put_nowait((name, emf_logger))
        except queue.Full:
            self._warn_dropped(name)

    def join(self) -> None:
        """Wait until every queued metric has been sent or failed: for tests."""
        self._pending.join()

    def drain(self, timeout: float) -> int:
        """Wait up to `timeout` seconds for queued metrics; how many are left."""
        deadline = time.monotonic() + timeout

        with self._pending.all_tasks_done:
            while self._pending.unfinished_tasks:
                remaining = deadline - time.monotonic()

                if remaining <= 0:
                    break

                self._pending.all_tasks_done.wait(remaining)

            return self._pending.unfinished_tasks

    def _start(self) -> None:
        with self._start_lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._send_pending, name="metrics", daemon=True
                )
                self._thread.start()

    def _send_pending(self) -> None:
        while True:
            name, emf_logger = self._pending.get()

            try:
                emf_logger.flush_sync()
            except Exception:
                logger.warning("Could not send metric %s", name, exc_info=True)
            finally:
                self._pending.task_done()

    def _warn_dropped(self, name: str) -> None:
        now = time.monotonic()

        if (
            self._dropped_warned_at is not None
            and now - self._dropped_warned_at < _DROPPED_WARNING_SECONDS
        ):
            return

        self._dropped_warned_at = now
        logger.warning(
            "Dropped metric %s: %d waiting to be sent, the agent may be stuck",
            name,
            self._limit,
        )


_sender = _Sender(PENDING_LIMIT)


def configure(*, enabled: bool) -> None:
    """Turn sending on or off; only entry points call this."""
    global _enabled  # noqa: PLW0603

    _enabled = enabled


def drain(timeout: float = DRAIN_SECONDS) -> None:
    """Give queued metrics up to `timeout` seconds to be sent, as the app stops.

    Bounded, so a stuck agent cannot hold up shutdown: what is still queued after
    `timeout` is lost, with a warning.
    """
    left = _sender.drain(timeout)

    if left:
        logger.warning("Stopped with %d metrics not sent", left)


def counter(
    name: str, value: float = 1, dimensions: Mapping[str, str] | None = None
) -> None:
    """Count `value` occurrences of `name`."""
    _emit(name, value, COUNT, dimensions)


def millis(
    name: str, value: float, dimensions: Mapping[str, str] | None = None
) -> None:
    """Record a duration of `value` milliseconds."""
    _emit(name, value, MILLISECONDS, dimensions)


def gauge(name: str, value: float, dimensions: Mapping[str, str] | None = None) -> None:
    """Record `value` as it is now, with no unit."""
    _emit(name, value, NONE, dimensions)


@contextlib.contextmanager
def timer(name: str, dimensions: Mapping[str, str] | None = None) -> Iterator[None]:
    """Time the block in milliseconds, whether it finishes or raises."""
    started = time.perf_counter()

    try:
        yield
    finally:
        millis(name, (time.perf_counter() - started) * 1000, dimensions)


def _emit(
    name: str, value: float, unit: str, dimensions: Mapping[str, str] | None
) -> None:
    """Queue one metric with only the given dimensions, not the library's defaults."""
    if not _enabled:
        return

    try:
        emf_logger = metrics_logger_factory.create_metrics_logger()

        emf_logger.set_dimensions(dict(dimensions or {}))
        emf_logger.put_metric(
            name, value, unit, storage_resolution.StorageResolution.STANDARD
        )

        _sender.send(name, emf_logger)
    except Exception:
        logger.warning("Could not send metric %s", name, exc_info=True)
