"""Oct22 independent adverse probes; strict xfails are newly reproduced OPEN defects.

No production policy changes. Existing 15 xfails are reviewed separately. All
positions, queues, SMTP and journals here use temporary, synthetic fixtures.
"""
import json
import threading
import time
from datetime import timedelta
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from app.alerts.base import DeliveryResult
from app.alerts.outbox import OutboxAlerts
from app.broker.upstox import BrokerError
from app.engine.live_safety import LiveSafety
from app.market_data.models import Decision, FeedState
from app.storage.bounded_journal import BoundedJournal
from app.utils.deadline_lane import DeadlineLane
from tests.test_engine import make_engine, inputs_for, uptrend_candles
from tests.test_oct21_incident_safety import live_runner, eventually


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="PR01: timed-out intent persists late without entry_key or withdrawal")
def test_late_intent_persistence_cannot_send_a_refused_setup(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    sent = []
    notifier = Mock()
    notifier.name, notifier.last_error = "email", ""
    notifier.configured.return_value = notifier.healthy.return_value = True
    notifier.send.side_effect = lambda s, b: (sent.append(s), DeliveryResult("email", True, 1))[1]
    engine.alerts.notifiers = [notifier]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    engine.alerts = box
    gate = threading.Event()
    try:
        assert box.io.call(lambda: gate.wait(10), .01, False) is False
        result = engine.run_cycle(inputs_for(uptrend_candles()))
        assert result.decision is Decision.NO_TRADE and engine.position is None
        gate.set()
        eventually(lambda: bool(sent))
        records = [json.loads(p.read_text()) for p in box.root.glob("*.json")]
        assert any(r["state"] == "WITHDRAWN" or r.get("corrects") for r in records), sent
    finally:
        gate.set()
        box.close()


# P0 2026-10-22: strict xfail removed - PR02 fixed; this original reproduction now passes unchanged.
@pytest.mark.parametrize("date_kind", ["missing", "future"])
def test_unclean_marker_requires_verified_earlier_day(tmp_path, monkeypatch, date_kind):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    marker = runner.settings.storage.data_path() / "safety_session.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    prior = {"state": "ARMED"}
    if date_kind == "future":
        prior["started_at"] = (now[0] + timedelta(days=1)).isoformat()
    marker.write_text(json.dumps(prior))
    safety, refused = None, False
    try:
        try:
            safety = LiveSafety(runner)
        except BrokerError:
            refused = True
        assert refused
    finally:
        if safety:
            safety.close()


# P0 2026-10-22: strict xfail removed - PR03 fixed; this original reproduction now passes unchanged.
def test_full_queue_reserves_durability_for_an_exit(tmp_path):
    engine, _, raw = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    position = engine.position
    journal = BoundedJournal(raw)
    journal.lane.close(1)
    journal.lane = DeadlineLane("audit-saturated-journal", capacity=1)
    journal.store.lane = journal.lane
    engine.journal = journal
    gate = threading.Event()
    try:
        journal.lane.call(lambda: gate.wait(10), .01, False)
        journal.lane.call(lambda: True, .01, False, critical=True)
        engine.monitor_price(result.snapshot.timestamp, position.plan.stop - 10, 1)
        assert engine.position is None and journal.lane.dropped > 0
    finally:
        gate.set()
        journal.close(3)
    rows = raw.store.read("position_state.csv")
    assert any(json.loads(r["state_json"])["position"]["is_open"] is False for r in rows)


# P0 2026-10-22: strict xfail removed - PR04 fixed; this original reproduction now passes unchanged.
def test_exit_notification_exception_still_finalises_accounting_exactly_once(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    pos = engine.position
    original = engine.alerts.send_exit
    engine.alerts.send_exit = Mock(side_effect=RuntimeError("injected exit formatting/delivery failure"))
    with pytest.raises(RuntimeError):
        engine.monitor_price(result.snapshot.timestamp, pos.plan.stop - 10, 1)
    engine.alerts.send_exit = original
    engine.monitor_price(result.snapshot.timestamp, pos.plan.stop - 10, 1)
    assert engine.risk.state.trades_taken == 1 and len(engine.closed_positions) == 1


# P0 2026-10-22: strict xfail removed - PR05 fixed; this original reproduction now passes unchanged.
def test_shutdown_without_market_inputs_cannot_mark_open_position_clean(tmp_path, monkeypatch):
    runner, _, _ = live_runner(tmp_path, monkeypatch)
    runner.feed.health, runner.feed.stop = lambda: {}, lambda: None
    safety = LiveSafety(runner)
    runner.build_inputs = lambda _: None
    try:
        runner.shutdown()
        assert runner.engine.position is not None and runner.engine.position.is_open
    finally:
        safety.close()
    assert json.loads(safety.marker.read_text())["state"] != "CLEAN"


# P0 2026-10-22: strict xfail removed - PR06 fixed; this original reproduction now passes unchanged.
def test_shutdown_with_disconnected_feed_does_not_price_exit_from_chain(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    runner.feed.health, runner.feed.stop = lambda: {}, lambda: None
    safety = LiveSafety(runner)
    runner.feed.state = FeedState.DISCONNECTED
    runner.build_inputs = lambda _: inputs_for(uptrend_candles())
    try:
        runner.shutdown()
        assert len(runner.engine.closed_positions) == 1
        assert runner.engine.closed_positions[0].exit_premium is None
    finally:
        safety.close()


def test_unsaturated_exit_control_commits_one_closed_recovery_record(tmp_path):
    engine, _, raw = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    pos = engine.position
    engine.monitor_price(result.snapshot.timestamp, pos.plan.stop - 10, 1)
    engine.monitor_price(result.snapshot.timestamp, pos.plan.stop - 10, 1)
    rows = raw.store.read("position_state.csv")
    assert sum(json.loads(r["state_json"])["position"]["is_open"] is False for r in rows) == 1
    assert engine.risk.state.trades_taken == 1


# P0 2026-10-22: strict xfail removed - PR08 fixed; this original reproduction now passes unchanged.
def test_restored_position_without_snapshot_is_not_falsely_monitored(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    pos = runner.engine.position
    runner.engine.last_snapshot = None  # recover_state restores position, not this snapshot
    quotes(pos.plan.stop - 10, 1)
    safety = LiveSafety(runner, interval=.02)
    try:
        eventually(lambda: safety.checked >= 3)
        assert runner.engine.position is None or not safety.status()["healthy"]
    finally:
        safety.close()


# P0 2026-10-22: strict xfail removed - PR09 fixed; this original reproduction now passes unchanged.
def test_supervision_report_does_not_claim_fresh_risk_lag_from_stale_status(tmp_path, monkeypatch):
    from research import supervised_session_monitor as monitor
    monkeypatch.setattr(monitor, "DATA", tmp_path / "data")
    sampled = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    row = {"sampled_at": sampled.isoformat(), "status_at": (sampled - timedelta(minutes=10)).isoformat(),
           "running": True, "risk": {"lag_seconds": .1, "max_check_interval_seconds": .2},
           "lanes": {"journal": {"queued": 0}}}
    (tmp_path / "samples-2026-01-05.jsonl").write_text(json.dumps(row) + "\n")
    monitor.report("2026-01-05", tmp_path)
    report = json.loads((tmp_path / "report-2026-01-05.json").read_text())
    assert report["sampled"].get("stale_status_samples", 0) == 1 or report["sampled"]["risk_lag_max"] is None


# Stabilization 2026-10-22: strict xfail removed - PR07 fixed; this original reproduction now passes unchanged.
def test_entry_guard_has_a_bound_when_market_state_is_locked(tmp_path, monkeypatch):
    runner, _, _ = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner)
    entered, done = threading.Event(), threading.Event()
    def commit_guard():
        with runner.engine.position_lock:
            entered.set()
            safety.entry_blocks(runner.engine.last_snapshot)
        done.set()
    thread = threading.Thread(target=commit_guard)
    try:
        with runner.state._lock:
            thread.start()
            eventually(entered.is_set)
            responsive = done.wait(.2)
        thread.join(2)
        assert responsive
    finally:
        thread.join(2)
        safety.close()
