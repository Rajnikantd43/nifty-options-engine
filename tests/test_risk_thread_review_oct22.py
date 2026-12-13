"""Independent review of the live position-risk thread (Claude, 21 Oct night).

Pins CURRENT behaviour; no production policy is changed. Strict xfails document
open defects for docs/PAPER_ENTRY_GATE_POLICY_REVIEW.md and
docs/RISK_THREAD_INDEPENDENT_REVIEW_CHECKLIST.md. Synthetic fixtures only.
"""
import threading
import time
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.alerts.base import DeliveryResult
from app.alerts.outbox import OutboxAlerts
from app.engine.live_safety import LiveSafety
from app.market_data.models import Decision, Tick
from tests.test_engine import inputs_for, make_engine, uptrend_candles
from tests.test_oct21_incident_safety import eventually, live_runner


def breach(runner, now, underlying_age=0, option_age=0, premium=1):
    pos = runner.engine.position
    runner.state.on_tick(Tick(runner.settings.instruments.underlying_key,
                              now[0] - timedelta(seconds=underlying_age), pos.plan.stop - 10))
    runner.state.on_tick(Tick(pos.contract.instrument_key, now[0] - timedelta(seconds=option_age),
                              premium, bid_price=premium))


@pytest.mark.xfail(strict=True, reason="GATE-1: an entry refused for want of a 0.5 s remote receipt "
                                       "still has its queued setup email delivered afterwards")
def test_refused_entry_never_delivers_its_queued_entry_email(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    sent = []
    smtp = Mock()
    smtp.name, smtp.last_error = "email", ""
    smtp.configured.return_value = smtp.healthy.return_value = True
    smtp.send.side_effect = lambda s, b: (time.sleep(1), sent.append(s), DeliveryResult("email", True, 1))[2]
    engine.alerts.notifiers = [smtp]
    engine.alerts = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    try:
        result = engine.run_cycle(inputs_for(uptrend_candles()))
        assert result.decision is Decision.NO_TRADE and engine.position is None   # entry refused (current)
        time.sleep(2.5)
        assert sent == []                                                        # fails today: phantom email
    finally:
        engine.alerts.close()


def test_risk_thread_and_cycle_racing_on_a_breach_close_exactly_once(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    position_id = runner.engine.position.position_id
    snapshot = runner.engine.last_snapshot
    safety = LiveSafety(runner, interval=.01)
    stop = threading.Event()

    def cycle_side():
        while not stop.is_set():
            runner.engine._monitor_position(replace(snapshot, timestamp=now[0], spot=runner.engine.position.plan.stop - 10)
                                            if runner.engine.position else snapshot)
    racer = threading.Thread(target=cycle_side)
    try:
        racer.start()
        breach(runner, now)
        eventually(lambda: runner.engine.position is None)
        time.sleep(.3)
    finally:
        stop.set()
        racer.join(2)
        safety.close()
    assert len(runner.engine.closed_positions) == 1
    rows = [r for r in runner.journal.target.store.read("paper_trades.csv") if r["position_id"] == position_id]
    assert [r["status"] for r in rows].count("CLOSED") == 1


def test_stale_option_quote_gives_an_unpriced_spot_stop_not_a_stale_fill(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.05)
    try:
        now[0] += timedelta(seconds=60)
        breach(runner, now, option_age=60)                     # spot fresh, option 60 s old
        eventually(lambda: runner.engine.position is None)
        closed = runner.engine.closed_positions[0]
        assert closed.exit_reason == "STOP_LOSS" and closed.exit_premium is None
        assert runner.risk.state.valuation_incomplete          # existing rule: later entries blocked
    finally:
        safety.close()


@pytest.mark.parametrize("age", [60, -30])                    # stale, and future-dated
def test_stale_or_future_underlying_preserves_the_position(tmp_path, monkeypatch, age):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    position = runner.engine.position
    safety = LiveSafety(runner, interval=.05)
    try:
        now[0] += timedelta(seconds=60)
        breach(runner, now, underlying_age=age)
        eventually(lambda: safety.reason == "UNDERLYING_STALE_POSITION_PRESERVED")
        time.sleep(.3)
        assert runner.engine.position is position and position.is_open
        assert not safety.status()["healthy"]
    finally:
        safety.close()


def test_a_monitor_exception_latches_entries_closed_and_checks_continue(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("synthetic")
    safety = LiveSafety(runner, interval=.02)
    runner.monitor_position = boom
    try:
        eventually(lambda: len(calls) >= 3)
        assert safety.latched == "POSITION_MONITOR_FAILED"
        assert "POSITION_MONITOR_FAILED" in safety.entry_blocks(runner.engine.last_snapshot)
        assert not safety.status()["healthy"]
    finally:
        safety.close()


def test_a_held_position_lock_latches_a_monitor_gap_and_exits_resume_after(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.05)
    held = threading.Event()
    release = threading.Event()

    def hog():
        with runner.engine.position_lock:
            held.set()
            release.wait(10)
    thread = threading.Thread(target=hog)
    try:
        thread.start()
        eventually(held.is_set)
        time.sleep(2.3)
        assert safety.reason == "POSITION_LOCK_BUSY"
        release.set()
        thread.join(2)
        eventually(lambda: safety.latched == "POSITION_MONITOR_GAP_REQUIRES_REVIEW")
        breach(runner, now)
        eventually(lambda: runner.engine.position is None)   # exits still work after the gap
        assert "POSITION_MONITOR_GAP_REQUIRES_REVIEW" in safety.entry_blocks(runner.engine.last_snapshot)
    finally:
        release.set()
        safety.close()


def test_close_stops_the_risk_worker(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.02)
    eventually(lambda: safety.checked > 3)
    safety.close()
    assert not safety.worker.is_alive()
    count = safety.checked
    time.sleep(.2)
    assert safety.checked == count


# ------------------------------------------------------------------ GATE-1 mitigation (21 Oct night)
def _refusing_outbox(tmp_path, send):
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    smtp = Mock()
    smtp.name, smtp.last_error = "email", ""
    smtp.configured.return_value = smtp.healthy.return_value = True
    smtp.send.side_effect = send
    engine.alerts.notifiers = [smtp]
    engine.alerts = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    return engine


def test_refused_entry_still_queued_is_withdrawn_and_never_sent(tmp_path):
    import json
    gate, sent = threading.Event(), []

    def send(subject, body):
        if subject.startswith("OPS busy"):
            gate.wait(10)                                # delivery worker busy: the entry stays PENDING
        sent.append(subject)
        return DeliveryResult("email", True, 1)
    engine = _refusing_outbox(tmp_path, send)
    try:
        engine.alerts.notify("OPS busy", "occupies the delivery lane")
        eventually(lambda: engine.alerts.delivery.active_since is not None)
        result = engine.run_cycle(inputs_for(uptrend_candles()))
        assert result.decision is Decision.NO_TRADE and engine.position is None
        states = {json.loads(p.read_text())["subject"][:20]: json.loads(p.read_text())["state"]
                  for p in (tmp_path / "outbox").glob("*.json")}
        assert "WITHDRAWN" in states.values()
        gate.set()
        time.sleep(1.0)
        assert sent == ["OPS busy"]                      # the setup email was never sent
    finally:
        gate.set()
        engine.alerts.close()


def test_refused_entry_already_sending_gets_a_not_opened_notice(tmp_path):
    sent = []

    def send(subject, body):
        time.sleep(1)                                    # SMTP slower than the 0.5 s receipt window
        sent.append(subject)
        return DeliveryResult("email", True, 1)
    engine = _refusing_outbox(tmp_path, send)
    try:
        result = engine.run_cycle(inputs_for(uptrend_candles()))
        assert result.decision is Decision.NO_TRADE and engine.position is None
        eventually(lambda: len(sent) == 2, timeout=6)
        assert "setup" in sent[0].lower() and "NOT opened" in sent[1]
        assert "ENTRY" not in sent[1].upper()            # the notice itself never expires as an entry
    finally:
        engine.alerts.close()
