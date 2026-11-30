"""Client-side MongoDB operation timeouts, and translation of timeout failures into a
domain exception.

Most operations run inside a repository method, so the timeout is applied per method,
sized to what the method does (see the tier constants), rather than as one app-wide
timeout. Each method is wrapped in ``pymongo.timeout``: the deadline set on entering
the method covers every operation it awaits, and a nested ``pymongo.timeout`` can only
shorten it, never extend it.

A method that spans several operations (for example ``list_documents``) is decorated on
its own; the helpers it calls are left unwrapped so they inherit the outer deadline.
Do not decorate a method that also waits on something other than Mongo (S3, say): that
time would count against the deadline. Decorate the Mongo part of it instead.

Deliberately not timed: index creation (``ensure_indexes``) and startup migrations.
They must finish however long they take, and they run before the service takes
requests.
"""

from __future__ import annotations

import functools
import http
import logging
import math
import os
from typing import TYPE_CHECKING, Any, NoReturn, cast

import fastapi
import fastapi.responses
import pymongo
import pymongo.errors

from app.common import metrics

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# The exception type reported for structured (ECS) logging, so logs can be keyed on it.
EXCEPTION_TYPE = "MongoTimeout"


def _env_seconds(name: str, default: float) -> float:
    """The timeout for a tier, or ``default`` when ``MONGO_{name}_SECONDS`` is unset.

    Raises:
        ValueError: if it is set to anything but a finite number above 0.
    """
    variable = f"MONGO_{name}_SECONDS"
    raw = os.environ.get(variable)
    if raw is None:
        return default
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        message = f"{variable} must be a finite number of seconds above 0, not {raw!r}"
        raise ValueError(message)
    return seconds


# A single document / indexed lookup: ``find_one``, ``insert_one``, ``update_one`` by
# ``_id``, and upserts. FAST <= STANDARD <= HEAVY.
FAST: float = _env_seconds("FAST", 2.0)
# A filtered find with a limit, or ``count_documents``.
STANDARD: float = _env_seconds("STANDARD", 5.0)
# Aggregations, ``update_many``/``delete_many``, ``bulk_write``, exports.
HEAVY: float = _env_seconds("HEAVY", 30.0)

# Counted with a ``Tier`` dimension each time an operation times out.
TIMEOUTS_METRIC = "MongoTimeouts"


def _tier(timeout: float) -> str:
    """The tier's name for a timeout, as a metric dimension. The first that matches,
    as tiers configured to the same seconds cannot be told apart."""
    tiers = {"FAST": FAST, "STANDARD": STANDARD, "HEAVY": HEAVY}
    return next(
        (name for name, seconds in tiers.items() if seconds == timeout), "OTHER"
    )


class MongoTimeoutError(RuntimeError):
    """Raised when a MongoDB operation exceeds its client-side timeout.

    ``operation`` and ``timeout`` are the method and the seconds of its tier. When the
    failure is logged, they appear as ECS extras (``operation``, ``timeout_seconds``)
    alongside ``exception_type``.
    """

    exception_type = EXCEPTION_TYPE

    def __init__(self, message: str, *, operation: str, timeout: float) -> None:
        super().__init__(message)
        self.operation = operation
        self.timeout = timeout


def _raise_if_timeout(
    error: pymongo.errors.PyMongoError, operation: str, timeout: float
) -> NoReturn:
    """Log and raise `MongoTimeoutError` for a timeout; re-raise anything else as it
    was, so existing handling (for example of `DuplicateKeyError`) is preserved."""
    if not error.timeout:
        raise error

    logger.error(
        "MongoDB operation %s timed out after %gs",
        operation,
        timeout,
        extra={
            "exception_type": EXCEPTION_TYPE,
            "operation": operation,
            "timeout_seconds": timeout,
        },
        exc_info=error,
    )
    message = f"MongoDB operation {operation!r} timed out after {timeout:g}s"
    raise MongoTimeoutError(message, operation=operation, timeout=timeout) from error


def mongo[F: Callable[..., Awaitable[Any]]](timeout: float) -> Callable[[F], F]:
    """Wrap an async repository method in a ``pymongo.timeout`` of ``timeout`` seconds."""

    def decorate(func: F) -> F:
        operation = func.__qualname__

        @functools.wraps(func)
        async def timed(*args: Any, **kwargs: Any) -> Any:
            with pymongo.timeout(timeout):
                try:
                    return await func(*args, **kwargs)
                except pymongo.errors.PyMongoError as error:
                    if error.timeout:
                        await metrics.counter(
                            TIMEOUTS_METRIC, 1, {"Tier": _tier(timeout)}
                        )
                    _raise_if_timeout(error, operation, timeout)

        return cast("F", timed)

    return decorate


async def handle(_request: fastapi.Request, _error: Exception) -> fastapi.Response:
    """Answer a request whose MongoDB operation timed out: try again later."""
    return fastapi.responses.JSONResponse(
        status_code=http.HTTPStatus.SERVICE_UNAVAILABLE,
        content={"detail": "The service is busy. Try again shortly."},
        headers={"Retry-After": "5"},
    )
