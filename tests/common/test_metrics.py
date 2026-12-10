from __future__ import annotations

import json
import logging
import threading

import pytest
from aws_embedded_metrics import storage_resolution
from aws_embedded_metrics.environment import environment_detector, local_environment
from aws_embedded_metrics.logger import metrics_logger_factory

from app.common import metrics

# Long enough for a working sender, short enough that a broken test fails quickly.
_WAIT_SECONDS = 5


@pytest.fixture
def enabled(monkeypatch) -> None:
    monkeypatch.setattr(metrics, "_enabled", True)  # noqa: FBT003


@pytest.fixture(autouse=True)
def sender(monkeypatch):
    """A sender of the test's own, so no metric queued by one test reaches another."""
    fresh = metrics._Sender(metrics.PENDING_LIMIT)
    monkeypatch.setattr(metrics, "_sender", fresh)
    return fresh


@pytest.fixture
def metrics_logger(mocker):
    made = mocker.MagicMock()
    mocker.patch.object(
        metrics_logger_factory, "create_metrics_logger", return_value=made
    )
    return made


class _StuckAgent:
    """An agent that stops reading: each send blocks until it is released."""

    def __init__(self) -> None:
        self.sending = threading.Event()
        self.released = threading.Event()

    def read(self) -> None:
        self.sending.set()
        self.released.wait(_WAIT_SECONDS)


@pytest.fixture
def stuck_agent(metrics_logger):
    agent = _StuckAgent()
    metrics_logger.flush_sync.side_effect = agent.read
    yield agent
    agent.released.set()


_EMITTERS = {
    "counter": (metrics.counter, metrics.COUNT),
    "millis": (metrics.millis, metrics.MILLISECONDS),
    "gauge": (metrics.gauge, metrics.NONE),
}


@pytest.mark.usefixtures("enabled")
class TestEmittingAMetric:
    @pytest.mark.parametrize(("emit", "unit"), _EMITTERS.values(), ids=_EMITTERS)
    def test_puts_it_with_its_unit_and_sends_it(
        self, sender, metrics_logger, emit, unit
    ):
        emit("ConversionSaved", 3)
        sender.join()

        metrics_logger.put_metric.assert_called_once_with(
            "ConversionSaved", 3, unit, storage_resolution.StorageResolution.STANDARD
        )
        metrics_logger.flush_sync.assert_called_once_with()

    def test_is_sent_on_the_metrics_thread(self, sender, metrics_logger):
        """Not on the pool shared with S3 and SQS calls, which a stuck agent would
        otherwise fill."""
        sent_on = []
        metrics_logger.flush_sync.side_effect = lambda: sent_on.append(
            threading.current_thread().name
        )

        metrics.counter("ConversionSaved")
        sender.join()

        assert sent_on == ["metrics"]

    @pytest.mark.usefixtures("metrics_logger")
    def test_returns_before_it_is_sent(self, stuck_agent):
        metrics.counter("ConversionSaved")

        assert stuck_agent.sending.wait(_WAIT_SECONDS)

    @pytest.mark.parametrize(("emit", "_unit"), _EMITTERS.values(), ids=_EMITTERS)
    def test_has_only_the_dimensions_it_is_given(self, metrics_logger, emit, _unit):
        emit("ConversionFailed", 1, {"Outcome": "final"})

        metrics_logger.set_dimensions.assert_called_once_with({"Outcome": "final"})

    def test_without_dimensions_has_none(self, metrics_logger):
        metrics.counter("ConversionSaved")

        metrics_logger.set_dimensions.assert_called_once_with({})


class TestMetricsSwitchedOff:
    @pytest.mark.parametrize(("emit", "_unit"), _EMITTERS.values(), ids=_EMITTERS)
    def test_sends_nothing(self, monkeypatch, sender, metrics_logger, emit, _unit):
        monkeypatch.setattr(metrics, "_enabled", False)  # noqa: FBT003

        emit("ConversionSaved", 1)
        sender.join()

        metrics_logger_factory.create_metrics_logger.assert_not_called()
        metrics_logger.flush_sync.assert_not_called()


class TestConfigure:
    def test_turns_sending_on_and_off(self, monkeypatch):
        monkeypatch.setattr(metrics, "_enabled", False)  # noqa: FBT003

        metrics.configure(enabled=True)
        assert metrics._enabled is True

        metrics.configure(enabled=False)
        assert metrics._enabled is False


@pytest.mark.usefixtures("enabled")
class TestAMetricThatCannotBeSent:
    @pytest.mark.parametrize("step", ["put_metric", "flush_sync"])
    def test_is_logged_and_dropped(self, sender, metrics_logger, step, caplog):
        getattr(metrics_logger, step).side_effect = OSError("agent away")

        with caplog.at_level(logging.WARNING, logger="app.common.metrics"):
            metrics.counter("ConversionSaved")
            sender.join()

        [record] = caplog.records
        assert record.getMessage() == "Could not send metric ConversionSaved"
        assert record.exc_info is not None

    def test_does_not_stop_the_next_being_sent(self, sender, metrics_logger):
        metrics_logger.flush_sync.side_effect = [OSError("agent away"), None]

        metrics.counter("ConversionSaved")
        metrics.counter("ConversionSaved")
        sender.join()

        assert metrics_logger.flush_sync.call_count == 2  # noqa: PLR2004


@pytest.mark.usefixtures("enabled")
class TestAStuckAgent:
    @pytest.fixture
    def sender(self, monkeypatch):
        small = metrics._Sender(2)
        monkeypatch.setattr(metrics, "_sender", small)
        return small

    def test_has_metrics_past_the_limit_dropped_and_logged_once(
        self, stuck_agent, caplog
    ):
        metrics.counter("ConversionSaved")
        assert stuck_agent.sending.wait(_WAIT_SECONDS)

        with caplog.at_level(logging.WARNING, logger="app.common.metrics"):
            for _ in range(4):
                metrics.counter("ConversionSaved")

        [record] = caplog.records
        assert record.getMessage() == (
            "Dropped metric ConversionSaved: 2 waiting to be sent, "
            "the agent may be stuck"
        )

    def test_sends_what_it_kept_once_the_agent_reads_again(
        self, sender, metrics_logger, stuck_agent
    ):
        metrics.counter("ConversionSaved")
        assert stuck_agent.sending.wait(_WAIT_SECONDS)
        for _ in range(4):
            metrics.counter("ConversionSaved")

        stuck_agent.released.set()
        sender.join()

        # The one being sent, and the two the queue held.
        assert metrics_logger.flush_sync.call_count == 3  # noqa: PLR2004


@pytest.mark.usefixtures("enabled")
class TestDrainingAsTheAppStops:
    def test_sends_what_is_queued(self, metrics_logger):
        metrics.counter("ConversionSaved")
        metrics.counter("ConversionSaved")

        metrics.drain()

        assert metrics_logger.flush_sync.call_count == 2  # noqa: PLR2004

    def test_gives_up_on_a_stuck_agent_and_logs_what_is_lost(self, stuck_agent, caplog):
        metrics.counter("ConversionSaved")
        assert stuck_agent.sending.wait(_WAIT_SECONDS)
        metrics.counter("ConversionSaved")

        with caplog.at_level(logging.WARNING, logger="app.common.metrics"):
            metrics.drain(timeout=0.05)

        [record] = caplog.records
        assert record.getMessage() == "Stopped with 2 metrics not sent"

    def test_with_nothing_queued_returns_at_once(self, caplog):
        with caplog.at_level(logging.WARNING, logger="app.common.metrics"):
            metrics.drain(timeout=0)

        assert caplog.records == []


@pytest.mark.usefixtures("enabled")
class TestTimingABlock:
    def test_sends_its_duration_in_milliseconds(self, metrics_logger):
        with metrics.timer("ConversionDuration", {"Size": "small"}):
            pass

        [(name, milliseconds, unit, _)] = [
            c.args for c in metrics_logger.put_metric.call_args_list
        ]
        assert (name, unit) == ("ConversionDuration", metrics.MILLISECONDS)
        assert milliseconds >= 0
        metrics_logger.set_dimensions.assert_called_once_with({"Size": "small"})

    def test_that_raises_is_timed_and_its_error_kept(self, metrics_logger):
        def timed_failure() -> None:
            with metrics.timer("ConversionDuration"):
                message = "database unavailable"
                raise RuntimeError(message)

        with pytest.raises(RuntimeError, match="database unavailable"):
            timed_failure()

        metrics_logger.put_metric.assert_called_once()


@pytest.mark.usefixtures("enabled")
class TestTheRealLibrary:
    def test_writes_emf_to_stdout(self, monkeypatch, sender, capsys):
        """What ``AWS_EMF_ENVIRONMENT=local`` chooses. The library reads that at
        import, so its cached environment is set instead (and restored after)."""
        monkeypatch.setattr(
            environment_detector.EnvironmentCache,
            "environment",
            local_environment.LocalEnvironment(),
        )

        metrics.counter("ConversionFailed", 1, {"Outcome": "final"})
        sender.join()

        [line] = capsys.readouterr().out.splitlines()
        emitted = json.loads(line)
        [directive] = emitted["_aws"]["CloudWatchMetrics"]
        assert directive["Dimensions"] == [["Outcome"]]
        assert directive["Metrics"] == [{"Name": "ConversionFailed", "Unit": "Count"}]
        assert (emitted["ConversionFailed"], emitted["Outcome"]) == (1, "final")
