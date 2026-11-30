from __future__ import annotations

import json
import logging
import queue
import threading
import time

import pytest
from aws_embedded_metrics import storage_resolution
from aws_embedded_metrics.environment import environment_detector, local_environment
from aws_embedded_metrics.logger import metrics_logger_factory

from app import config
from app.common import metrics


def _with_metrics(mocker, *, enabled: bool) -> None:
    patched = config.get_config().model_copy(update={"enable_metrics": enabled})
    mocker.patch.object(config, "get_config", return_value=patched)


def _drain() -> None:
    """Wait until the sender has sent everything queued so far."""
    metrics._pending.join()


@pytest.fixture
def enabled(mocker) -> None:
    _with_metrics(mocker, enabled=True)


@pytest.fixture(autouse=True)
def _nothing_left_to_send():
    """So no test's metrics are sent while the next one runs."""
    yield
    _drain()


@pytest.fixture
def metrics_logger(mocker):
    made = mocker.MagicMock()
    mocker.patch.object(
        metrics_logger_factory, "create_metrics_logger", return_value=made
    )
    return made


_EMITTERS = {
    "counter": (metrics.counter, metrics.COUNT),
    "millis": (metrics.millis, metrics.MILLISECONDS),
    "gauge": (metrics.gauge, metrics.NONE),
}


@pytest.mark.usefixtures("enabled")
class TestEmittingAMetric:
    @pytest.mark.parametrize(("emit", "unit"), _EMITTERS.values(), ids=_EMITTERS)
    async def test_puts_it_with_its_unit_and_flushes_it(
        self, metrics_logger, emit, unit
    ):
        await emit("GuidesSaved", 3)
        _drain()

        metrics_logger.put_metric.assert_called_once_with(
            "GuidesSaved", 3, unit, storage_resolution.StorageResolution.STANDARD
        )
        metrics_logger.flush_sync.assert_called_once_with()

    @pytest.mark.parametrize(("emit", "_unit"), _EMITTERS.values(), ids=_EMITTERS)
    async def test_has_only_the_dimensions_it_is_given(
        self, metrics_logger, emit, _unit
    ):
        await emit("MongoTimeouts", 1, {"Tier": "FAST"})

        metrics_logger.set_dimensions.assert_called_once_with({"Tier": "FAST"})

    async def test_without_dimensions_has_none(self, metrics_logger):
        await metrics.counter("GuidesSaved")

        metrics_logger.set_dimensions.assert_called_once_with({})


class TestMetricsSwitchedOff:
    @pytest.mark.parametrize(("emit", "_unit"), _EMITTERS.values(), ids=_EMITTERS)
    async def test_sends_nothing(self, mocker, metrics_logger, emit, _unit):
        _with_metrics(mocker, enabled=False)

        await emit("GuidesSaved", 1)

        metrics_logger_factory.create_metrics_logger.assert_not_called()
        metrics_logger.flush_sync.assert_not_called()


@pytest.mark.usefixtures("enabled")
class TestAMetricThatCannotBeSent:
    @pytest.mark.parametrize("step", ["put_metric", "flush_sync"])
    async def test_is_logged_and_dropped(self, metrics_logger, step, caplog):
        getattr(metrics_logger, step).side_effect = OSError("agent away")

        with caplog.at_level(logging.WARNING, logger="app.common.metrics"):
            await metrics.counter("GuidesSaved")
            _drain()

        [record] = caplog.records
        assert record.getMessage() == "Could not send metric GuidesSaved"
        assert record.exc_info is not None

    async def test_does_not_stop_the_next_being_sent(self, metrics_logger):
        metrics_logger.flush_sync.side_effect = [OSError("agent away"), None]

        await metrics.counter("GuidesSaved")
        await metrics.counter("GuidesSaved")
        _drain()

        assert metrics_logger.flush_sync.call_count == 2  # noqa: PLR2004


@pytest.mark.usefixtures("enabled")
class TestASlowAgent:
    async def test_does_not_hold_up_the_caller(self, metrics_logger):
        released = threading.Event()
        metrics_logger.flush_sync.side_effect = lambda: released.wait(5)
        started = time.perf_counter()

        try:
            await metrics.counter("GuidesSaved")
            elapsed = time.perf_counter() - started
        finally:
            released.set()

        assert elapsed < 1

        _drain()
        metrics_logger.flush_sync.assert_called_once_with()

    async def test_with_too_many_waiting_drops_the_metric(
        self, mocker, metrics_logger, caplog
    ):
        mocker.patch.object(metrics._pending, "put_nowait", side_effect=queue.Full)

        with caplog.at_level(logging.WARNING, logger="app.common.metrics"):
            await metrics.counter("GuidesSaved")

        [record] = caplog.records
        assert record.getMessage() == (
            "Dropped metric GuidesSaved: too many waiting to be sent"
        )
        metrics_logger.flush_sync.assert_not_called()


@pytest.mark.usefixtures("enabled")
class TestTimingABlock:
    async def test_sends_its_duration_in_milliseconds(self, metrics_logger):
        async with metrics.timer("GuideSaveDuration", {"Outcome": "saved"}):
            pass

        [(name, milliseconds, unit, _)] = [
            c.args for c in metrics_logger.put_metric.call_args_list
        ]
        assert (name, unit) == ("GuideSaveDuration", metrics.MILLISECONDS)
        assert milliseconds >= 0
        metrics_logger.set_dimensions.assert_called_once_with({"Outcome": "saved"})

    async def test_that_raises_is_timed_and_its_error_kept(self, metrics_logger):
        async def timed_failure() -> None:
            async with metrics.timer("GuideSaveDuration"):
                message = "database unavailable"
                raise RuntimeError(message)

        with pytest.raises(RuntimeError, match="database unavailable"):
            await timed_failure()

        _drain()
        metrics_logger.put_metric.assert_called_once()
        metrics_logger.flush_sync.assert_called_once_with()


@pytest.mark.usefixtures("enabled")
class TestTheRealLibrary:
    async def test_writes_emf_to_stdout_from_inside_the_event_loop(
        self, monkeypatch, capsys
    ):
        """What ``AWS_EMF_ENVIRONMENT=local`` chooses. The library reads that at
        import, so its cached environment is set instead (and restored after)."""
        monkeypatch.setattr(
            environment_detector.EnvironmentCache,
            "environment",
            local_environment.LocalEnvironment(),
        )

        await metrics.counter("MongoTimeouts", 1, {"Tier": "FAST"})
        _drain()

        [line] = capsys.readouterr().out.splitlines()
        emitted = json.loads(line)
        [directive] = emitted["_aws"]["CloudWatchMetrics"]
        assert directive["Dimensions"] == [["Tier"]]
        assert directive["Metrics"] == [{"Name": "MongoTimeouts", "Unit": "Count"}]
        assert (emitted["MongoTimeouts"], emitted["Tier"]) == (1, "FAST")
