"""Fault injection against live wiring; synthetic data, never provider calls."""
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import json
import os
from types import SimpleNamespace as NS
import threading
import time
from unittest.mock import Mock

import pytest
from app.utils.deadline_lane import DeadlineLane
from app.engine.live_safety import BoundedAnalyzer, LiveSafety
from app.engine.runner import Runner
from app.alerts.outbox import OutboxAlerts
from app.alerts.base import DeliveryResult
from app.market_data.models import Tick, FeedState, Decision, AIDecision
from tests.test_engine import make_engine, inputs_for, uptrend_candles
from tests.conftest import ist
from app.utils.time_utils import IST


def eventually(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.01)
    assert predicate()


def test_deadline_backpressure_and_late_success_never_clear_fault():
    lane = DeadlineLane("test-deadline", capacity=1)
    release = threading.Event()
    try:
        assert lane.call(lambda: release.wait(120), .02, False) is False
        assert lane.fault == "DEADLINE_EXCEEDED"
        assert lane.call(lambda: True, .01, False) is False
        lane.call(lambda: True, .01, False, critical=True)
        lane.call(lambda: True, .01, False, critical=True)
        assert lane.fault == "QUEUE_SATURATED"
        assert lane.queue.qsize() == 1
    finally:
        release.set()
        assert not lane.close(1)  # fault remains despite the late successful write


def test_late_ai_result_cannot_authorize_entry():
    event = threading.Event()
    analyzer = NS(analyse=lambda *_: (event.wait(120), AIDecision(available=True, raw_valid=True))[1],
                  available=lambda: True)
    bounded = BoundedAnalyzer(analyzer, .02)
    try:
        result = bounded.analyse(None, None)
        assert not result.available and result.error == "AI_DEADLINE_OR_UNAVAILABLE"
        event.set()
        eventually(lambda: bounded.lane.active_since is None)
        assert not bounded.available()
    finally:
        event.set()
        bounded.close()


def test_stale_commit_guard_cannot_open_a_paper_position(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.entry_guard = lambda _: ["STALE_DECISION_PROPOSAL"]
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert result.decision is Decision.SIGNAL_BLOCKED
    assert engine.position is None and engine.risk.state.alerts_sent == 0


@pytest.mark.skipif(os.environ.get("CI") == "true", reason="real wall-clock deadline test; unreliable on shared CI runners, run locally (see docs/TEST_RESULTS.md)")
def test_outbox_persists_before_delivery_and_restart_never_retries_unknown(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    gate = threading.Event()
    started = threading.Event()
    def send(*_):
        started.set()
        gate.wait(120)
        return DeliveryResult("email", True, 1)
    n = Mock(name="notifier")
    n.name, n.last_error = "email", ""
    n.configured.return_value = n.healthy.return_value = True
    n.send.side_effect = send
    engine.alerts.notifiers = [n]
    outbox = OutboxAlerts(engine.alerts, tmp_path / "outbox", capacity=1)
    try:
        assert outbox.notify("OPS critical", "preserve this intent")
        assert not outbox.last_deliveries[0].delivered
        eventually(started.is_set)
        files = list((tmp_path / "outbox").glob("*.json"))
        assert len(files) == 1 and json.loads(files[0].read_text())["state"] == "SENDING"
        assert not outbox.notify("OPS second", "queue saturated")
        assert outbox.fault == "OUTBOX_SATURATED"
    finally:
        gate.set()
        outbox.close()
    doc = json.loads(files[0].read_text())
    doc["state"] = "SENDING"  # crash after possible SMTP acceptance, before receipt commit
    files[0].write_text(json.dumps(doc))
    n.send.reset_mock()
    restarted = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    try:
        eventually(lambda: restarted.fault == "AMBIGUOUS_DELIVERY_AFTER_RESTART")
        n.send.assert_not_called()
        assert not restarted.healthy()
    finally:
        restarted.close()


def test_require_remote_is_not_weakened_to_queue_acceptance(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    outbox = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    try:
        assert not outbox.notify("entry", "queued is not delivered")
    finally:
        outbox.close()


def test_require_remote_can_accept_an_actual_confirmed_receipt(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    notifier = Mock()
    notifier.name, notifier.last_error = "email", ""
    notifier.configured.return_value = notifier.healthy.return_value = True
    notifier.send.return_value = DeliveryResult("email", True, 1)
    engine.alerts.notifiers = [notifier]
    outbox = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    try:
        assert outbox.notify("OPS", "confirmed remote"), outbox.status()
        assert outbox.last_deliveries[0].delivered
    finally:
        outbox.close()


def test_proposal_expiring_during_alert_persistence_does_not_fill(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.entry_guard = Mock(side_effect=[[], ["STALE_DECISION_PROPOSAL"]])
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert result.decision is Decision.SIGNAL_BLOCKED
    assert engine.position is None and engine.risk.state.alerts_sent == 0


def test_stale_cycle_cannot_exit_using_old_chain(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner)
    try:
        snapshot = runner.engine.last_snapshot
        now[0] += timedelta(seconds=30)
        result = runner.engine._monitor_position(snapshot)
        assert result.decision is Decision.HOLD
        assert "STALE_CYCLE_POSITION_PRESERVED" in result.notes
        assert runner.engine.position is not None
    finally:
        safety.close()


def test_resume_grace_and_verified_network_gate_preserve_failures(tmp_path):
    from intel.collector import Collector
    from intel.config import IntelConfig
    c = Collector(IntelConfig(enabled=True, data_dir=tmp_path), [NS(name="n", network=True)])
    now = datetime(2026, 10, 21, 10, 0, tzinfo=IST)
    c.failures["n"] = 3
    c.on_resume(now, 3600)
    c.connectivity_probe = Mock(side_effect=[False, True])
    assert not c.resume_network_ready(now + timedelta(seconds=59))
    c.connectivity_probe.assert_not_called()
    assert not c.resume_network_ready(now + timedelta(seconds=60))
    assert not c.resume_network_ready(now + timedelta(seconds=70))
    assert c.resume_network_ready(now + timedelta(seconds=90))
    assert c.failures["n"] == 3


def test_old_probe_completion_cannot_confirm_current_network(monkeypatch):
    from intel.connectivity import ConnectivityProbe
    probe = ConnectivityProbe(lambda: True)
    probe.worker = object()
    probe.result = True
    probe.finished_at = time.monotonic() - 10
    probe.done.set()
    assert not probe()
    assert probe()


def test_blocked_market_state_returns_unavailable_without_waiting_forever(tmp_path, monkeypatch):
    runner, _, _ = live_runner(tmp_path, monkeypatch)
    gate, held = threading.Event(), threading.Event()
    def hold():
        with runner.state._lock:
            held.set()
            gate.wait(120)
    thread = threading.Thread(target=hold)
    thread.start()
    try:
        eventually(held.is_set)
        started = time.monotonic()
        runner.monitor_position()
        assert time.monotonic() - started < .2
        assert runner._risk_data_reason == "UNDERLYING_STALE_POSITION_PRESERVED"
        assert runner.engine.position is not None
    finally:
        gate.set()
        thread.join(1)


def test_future_heartbeat_skew_boundary(tmp_path):
    from intel.health import trading_health
    from app.reports.early_alerts import engine_health_check
    now = datetime(2026, 10, 21, 10, 0, tzinfo=IST)
    status = dict(timestamp=(now + timedelta(seconds=6)).isoformat(), running=True,
                  storage_healthy=True, feed="CONNECTED")
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(status))
    assert trading_health(path, now)[0] == "UNKNOWN"
    streak = {}
    engine_health_check(status, now, streak)
    assert engine_health_check(status, now, streak)
    status["timestamp"] = (now + timedelta(seconds=5)).isoformat()
    path.write_text(json.dumps(status))
    assert trading_health(path, now)[0] == "HEALTHY"


def live_runner(tmp_path, monkeypatch):
    engine, _, journal = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert engine.position is not None
    runner = Runner(engine.settings)
    runner.engine, runner.risk, runner.journal = engine, engine.risk, journal
    runner.store, runner.alerts, runner.analyzer = journal.store, engine.alerts, engine.analyzer
    runner.feed = NS(state=FeedState.CONNECTED)
    now = [result.snapshot.timestamp]
    monkeypatch.setattr("app.engine.runner.now_ist", lambda: now[0])
    monkeypatch.setattr("app.engine.live_safety.now_ist", lambda: now[0])
    pos = engine.position
    def quotes(spot, premium):
        runner.state.on_tick(Tick(engine.settings.instruments.underlying_key, now[0], spot))
        runner.state.on_tick(Tick(pos.contract.instrument_key, now[0], premium, bid_price=premium))
    quotes(pos.entry_spot, pos.entry_premium)
    return runner, now, quotes


def test_feed_disconnect_preserves_position_without_stale_fill(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.05)
    try:
        runner.feed.state = FeedState.DISCONNECTED
        position = runner.engine.position
        quotes(position.plan.stop - 10, 1)
        eventually(lambda: safety.reason == "FEED_UNAVAILABLE_POSITION_PRESERVED")
        assert runner.engine.position is position and position.is_open
        assert not safety.status()["healthy"]
        runner.feed.state = FeedState.CONNECTED
        eventually(lambda: runner.engine.position is None)
        assert len(runner.engine.closed_positions) == 1
        assert "RECENT_MINUTE_CANDLE_GAP" in safety.entry_blocks(runner.engine.last_snapshot)
    finally:
        safety.close()


def test_risk_checks_continue_during_blocked_storage(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    gate = threading.Event()
    safety = LiveSafety(runner, interval=.05)
    try:
        assert safety.runner.journal.lane.call(lambda: gate.wait(120), .02, False) is False
        position = runner.engine.position
        quotes(position.plan.stop - 10, 1)
        eventually(lambda: runner.engine.position is None)
        assert len(runner.engine.closed_positions) == 1
        assert not safety.status()["healthy"]
        assert "CRITICAL_IO_UNHEALTHY" in safety.entry_blocks(runner.engine.last_snapshot)
        assert safety.runner.journal.lane.queue.qsize() <= 64
    finally:
        gate.set()
        safety.close()
    # P0 2026-10-22: an unclean close now writes UNRESOLVED with its reasons (it
    # previously left ARMED). Same invariant: never CLEAN, same-day restart refused.
    marker = json.loads(safety.marker.read_text())
    assert marker["state"] == "UNRESOLVED" and "JOURNAL_NOT_DRAINED" in marker["reasons"]
    with pytest.raises(Exception, match="reconcile"):
        LiveSafety(runner)


@pytest.mark.skipif(os.environ.get("CI") == "true", reason="real wall-clock deadline test; unreliable on shared CI runners, run locally (see docs/TEST_RESULTS.md)")
def test_real_120_second_io_failure_drill(tmp_path, monkeypatch):
    """Actual elapsed-time drill, no provider, email or protected-data writes."""
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    position = runner.engine.position
    durations = {}
    def delayed(name, result):
        started = time.monotonic()
        time.sleep(120)
        durations[name] = time.monotonic() - started
        return result
    notifier = Mock()
    notifier.name, notifier.last_error = "email", ""
    notifier.configured.return_value = notifier.healthy.return_value = True
    notifier.send.side_effect = lambda *_: delayed("email", DeliveryResult("email", True, 1))
    runner.alerts.notifiers = [notifier]
    runner.analyzer = NS(available=lambda: True,
                         analyse=lambda *_: delayed("ai", AIDecision(available=True, raw_valid=True)))
    safety = LiveSafety(runner, interval=.05)
    safety.runner.analyzer.timeout = .05
    started = time.monotonic()
    base = now[0]
    exit_requested = exit_latency = None
    try:
        assert runner.alerts.notify("OPS simulated delay", "local test only")
        assert not runner.analyzer.analyse(None, None).available
        assert runner.journal.lane.call(lambda: delayed("storage", True), .02, False) is False
        while time.monotonic() - started < 121:
            elapsed = time.monotonic() - started
            now[0] = base + timedelta(seconds=elapsed)
            if elapsed >= 100 and exit_requested is None:
                exit_requested = time.monotonic()
            quotes(position.plan.stop - 10 if exit_requested else position.entry_spot,
                   1 if exit_requested else position.entry_premium)
            if exit_requested and exit_latency is None and runner.engine.position is None:
                exit_latency = time.monotonic() - exit_requested
            time.sleep(.05)
        assert set(durations) == {"email", "ai", "storage"}
        assert min(durations.values()) >= 120 - 0.05   # time.sleep vs monotonic clock granularity on Windows runners
        assert exit_latency is not None and exit_latency < 2
        assert safety.checked > 250 and safety.max_interval < 2
        assert len(runner.engine.closed_positions) == 1
        assert not safety.status()["healthy"]
        assert not runner.analyzer.available()
        assert runner.alerts.fault == "DELIVERY_DEADLINE_UNKNOWN"
        measurement = {"elapsed_seconds": time.monotonic() - started,
                       "injected_seconds": durations, "risk_checks": safety.checked,
                       "max_intercheck_gap_seconds": safety.max_interval,
                       "stop_detection_seconds": exit_latency, "closed_positions": 1,
                       "status": safety.status(), "network_calls": 0,
                       "scope": "synthetic fixtures; not an OS freeze or market-hours acceptance test"}
        output = Path(__file__).resolve().parents[1] / "data/research/oct21_incident_remediation/failure-drill.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(measurement, indent=2))
    finally:
        safety.close()
    # P0 2026-10-22: unclean close writes UNRESOLVED with reasons (previously left ARMED); never CLEAN.
    marker = json.loads(safety.marker.read_text())
    assert marker["state"] == "UNRESOLVED" and marker["reasons"]


def test_blocked_log_handler_is_observable_without_blocking_producer():
    import logging
    from app.utils.bounded_logging import BoundedLogging
    gate = threading.Event()
    started = threading.Event()
    class SlowHandler(logging.Handler):
        def emit(self, record):
            started.set()
            gate.wait(120)
    target = SlowHandler()
    root = logging.getLogger()
    root.addHandler(target)
    bridge = BoundedLogging(capacity=1)
    try:
        begin = time.monotonic()
        root.warning("synthetic blocked log handler")
        assert time.monotonic() - begin < .2
        eventually(started.is_set)
        root.warning("queued")
        root.warning("saturated")
        assert not bridge.status()["healthy"] and bridge.status()["dropped"] == 1
    finally:
        gate.set()
        bridge.finish()
        root.removeHandler(target)
