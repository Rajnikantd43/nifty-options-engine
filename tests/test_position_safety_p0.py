"""P0 position-safety invariants (Claude, 22 Oct 2026, after Codex's post-recovery audit).

Synthetic fixtures under tmp_path only: no provider, network, email or order path.
Codex's original reproductions stay in tests/test_post_recovery_independent_audit.py.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from app.broker.upstox import BrokerError
from app.engine.live_safety import LiveSafety, prior_open_positions
from app.storage.bounded_journal import BoundedJournal
from app.utils import deadline_lane
from app.utils.deadline_lane import DeadlineLane
from tests.test_engine import inputs_for, make_engine, uptrend_candles
from tests.test_oct21_incident_safety import eventually, live_runner

ROOT = Path(__file__).resolve().parents[1]


def states(raw, position_id):
    """Durable is_open sequence for one position, in file order."""
    return [json.loads(r["state_json"])["position"]["is_open"]
            for r in raw.store.read("position_state.csv") if r["position_id"] == position_id]


def marker(safety):
    return json.loads(safety.marker.read_text())


# ------------------------------------------------------------------ P0-A durability
def test_reserved_jobs_overflow_in_admission_order_and_ordinary_jobs_are_shed():
    lane = DeadlineLane("p0-lane", capacity=3, reserve=1)
    gate, order = threading.Event(), []
    try:
        lane.call(lambda: gate.wait(10), .01, None)
        eventually(lambda: lane.active_since is not None)
        for name in ("a", "b"):
            lane.call(lambda n=name: order.append(n), .01, None, critical=True)
        receipts = []
        for name, reserved in (("c", False), ("X1", True), ("X2", True), ("d", False), ("X3", True)):
            r = []
            lane.call(lambda n=name: order.append(n), .01, None, critical=True, reserved=reserved, receipt=r)
            receipts.append((name, r[0]))
        assert receipts == [("c", "DROPPED"), ("X1", "QUEUED"), ("X2", "OVERFLOW"),
                            ("d", "DROPPED"), ("X3", "OVERFLOW")]
        gate.set()
        eventually(lambda: order == ["a", "b", "X1", "X2", "X3"])
        status = lane.status()
        assert status["dropped"] == 2 and status["overflowed"] == 2 and status["rejected"] == 0
    finally:
        gate.set()
        lane.close(2)


def test_saturated_exit_is_durable_in_order_and_confirmed(tmp_path):
    engine, _, raw = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    position = engine.position
    journal = BoundedJournal(raw)
    journal.lane.close(1)
    journal.lane = DeadlineLane("p0-saturated", capacity=2, reserve=0)
    journal.store.lane = journal.lane
    engine.journal = journal
    gate = threading.Event()
    try:
        journal.lane.call(lambda: gate.wait(10), .01, False)
        eventually(lambda: journal.lane.active_since is not None)
        journal.lane.call(lambda: True, .01, False, critical=True)
        journal.lane.call(lambda: True, .01, False, critical=True)
        engine.monitor_price(result.snapshot.timestamp, position.plan.stop - 10, 1)
        assert engine.position is None                               # execution: CLOSED
        assert journal.unresolved()[0]["status"] == "CLOSED"         # persistence: not yet confirmed
        assert journal.lane.dropped > 0 and journal.lane.overflowed == 1
    finally:
        gate.set()
        journal.close(3)
    assert states(raw, position.position_id)[-1] is False
    assert states(raw, position.position_id).count(False) == 1
    assert journal.unresolved() == [] and journal.emergency == ""
    assert engine.risk.state.trades_taken == 1


def test_failed_exit_write_is_an_emergency_until_reconciled(tmp_path):
    engine, _, raw = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    position = engine.position
    journal = BoundedJournal(raw)
    engine.journal = journal
    original = raw.write_paper_trade
    raw.write_paper_trade = lambda p: False                          # fsync'd append reported failure
    engine.monitor_price(result.snapshot.timestamp, position.plan.stop - 10, 1)
    assert engine.position is None
    eventually(lambda: journal.emergency == "POSITION_PERSISTENCE_FAILED")
    assert not journal.healthy
    assert [(t["status"], t["persistence"]) for t in journal.unresolved()] == [("CLOSED", "FAILED")]
    assert states(raw, position.position_id)[-1] is True             # disk still says OPEN
    raw.write_paper_trade = original
    assert journal.close(3) is False                                 # the lane fault stays latched
    assert states(raw, position.position_id)[-1] is False            # reconciled latest state
    assert journal.unresolved() == [] and journal.emergency          # emergency stays visible


def test_overflow_exhaustion_rejects_but_close_reconciles(tmp_path, monkeypatch):
    monkeypatch.setattr(deadline_lane, "OVERFLOW_LIMIT", 0)
    engine, _, raw = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    position = engine.position
    journal = BoundedJournal(raw)
    journal.lane.close(1)
    journal.lane = DeadlineLane("p0-exhausted", capacity=1)
    journal.store.lane = journal.lane
    engine.journal = journal
    gate = threading.Event()
    try:
        journal.lane.call(lambda: gate.wait(10), .01, False)
        eventually(lambda: journal.lane.active_since is not None)
        journal.lane.call(lambda: True, .01, False, critical=True)
        engine.monitor_price(result.snapshot.timestamp, position.plan.stop - 10, 1)
        assert journal.emergency == "POSITION_PERSISTENCE_REJECTED" and journal.lane.rejected == 1
    finally:
        gate.set()
        journal.close(3)
    assert states(raw, position.position_id)[-1] is False
    assert journal.unresolved() == []


def test_duplicate_exit_is_refused_and_recorded_once(tmp_path):
    engine, _, raw = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    position = engine.position
    journal = BoundedJournal(raw)
    engine.journal = journal
    try:
        engine.monitor_price(result.snapshot.timestamp, position.plan.stop - 10, 1)
        assert engine.monitor_price(result.snapshot.timestamp, position.plan.stop - 10, 1) is None
        assert journal.write_paper_trade(deepcopy(engine.closed_positions[0])) is False
        assert journal.emergency == "DUPLICATE_EXIT_REFUSED"
    finally:
        journal.close(3)
    assert states(raw, position.position_id).count(False) == 1
    assert engine.risk.state.trades_taken == 1 and len(engine.closed_positions) == 1


def test_exit_notification_failure_finalises_accounting_and_latches_entries(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.02)
    try:
        runner.engine.alerts.send_exit = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected"))
        quotes(runner.engine.position.plan.stop - 10, 1)
        eventually(lambda: safety.latched == "POSITION_MONITOR_FAILED")
        assert runner.engine.position is None and len(runner.engine.closed_positions) == 1
        assert runner.risk.state.trades_taken == 1
        assert "POSITION_MONITOR_FAILED" in safety.entry_blocks(runner.engine.last_snapshot)
    finally:
        safety.close()


def test_persistence_emergency_blocks_entries_alerts_once_and_is_never_clean(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.02)
    store = runner.journal.target.store
    original = store.append_one
    monkeypatch.setattr(store, "append_one",
                        lambda name, row: False if name == "position_state.csv" else original(name, row))
    try:
        quotes(runner.engine.position.plan.stop - 10, 1)
        eventually(lambda: runner.engine.position is None)
        eventually(lambda: bool(runner.journal.emergency))
        blocks = safety.entry_blocks(runner.engine.last_snapshot)
        assert "POSITION_PERSISTENCE_EMERGENCY" in blocks and "POSITION_PERSISTENCE_UNCONFIRMED" in blocks
        notice = safety.emergency_notice()
        assert notice and notice[0].startswith("OPS EMERGENCY") and safety.emergency_notice() is None
        assert safety.status()["persistence"]["unresolved"][0]["status"] == "CLOSED"
    finally:
        assert safety.close() is False
    record = marker(safety)
    assert record["state"] == "UNRESOLVED" and "POSITION_PERSISTENCE_UNCONFIRMED" in record["reasons"]
    with pytest.raises(BrokerError, match="reconcile"):
        LiveSafety(runner)


# ------------------------------------------------------------------ P0-B finality
def test_shutdown_with_open_position_is_unresolved_and_blocks_same_day_restart(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    runner.feed.health, runner.feed.stop = lambda: {}, lambda: None
    safety = LiveSafety(runner)
    position_id = runner.engine.position.position_id
    runner.build_inputs = lambda _: None
    try:
        runner.shutdown()
        assert runner.engine.position.is_open                        # never invented as closed
    finally:
        assert safety.close() is False
    record = marker(safety)
    assert record["state"] == "UNRESOLVED" and record["open_position_id"] == position_id
    assert "POSITION_STILL_OPEN" in record["reasons"]
    events = runner.journal.target.store.read("system_events.csv")
    assert any("UNRESOLVED" in " ".join(e.values()) for e in events)
    with pytest.raises(BrokerError, match="reconcile"):
        LiveSafety(runner)


def test_clean_marker_only_after_a_flat_fully_durable_close(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.02)
    try:
        quotes(runner.engine.position.plan.stop - 10, 1)
        eventually(lambda: runner.engine.position is None)
        eventually(lambda: runner.journal.unresolved() == [])
    finally:
        clean = safety.close()
    assert clean is True and marker(safety)["state"] == "CLEAN"


def test_forced_process_kill_leaves_no_false_finality(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    path = runner.settings.storage.data_path() / "safety_session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    script = ("import sys, time\nfrom pathlib import Path\n"
              "from app.utils.durable_artifacts import atomic_json\n"
              "atomic_json(Path(sys.argv[1]), {'state': 'ARMED', 'started_at': sys.argv[2]})\n"
              "print('armed', flush=True)\ntime.sleep(60)\n")
    child = subprocess.Popen([sys.executable, "-c", script, str(path), now[0].isoformat()],
                             cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "armed"
        child.kill()                                                  # TerminateProcess: no finalizers
        child.wait(10)
    finally:
        if child.poll() is None:
            child.kill()
        child.stdout.close()
    assert json.loads(path.read_text())["state"] == "ARMED"
    with pytest.raises(BrokerError, match="reconcile"):
        LiveSafety(runner)                                            # same day: refused


def test_next_day_restart_detects_prior_open_position_and_keeps_monitoring(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    data = runner.settings.storage.data_path()
    position = runner.engine.position
    (data / "safety_session.json").write_text(json.dumps({"state": "ARMED", "started_at": now[0].isoformat()}))
    now[0] += timedelta(days=1)                                       # crash yesterday, start today
    quotes(position.entry_spot, position.entry_premium)
    safety = LiveSafety(runner, interval=.02)
    try:
        assert safety.prior_session["day"] == "2026-09-28"
        assert safety.prior_open_positions == [f"2026-09-28:{position.position_id}"]
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in safety.entry_blocks(runner.engine.last_snapshot)
        eventually(lambda: safety.stop_evaluations >= 3)              # monitoring continues
        assert runner.engine.position is position and position.is_open
    finally:
        safety.close()
    # 24 Oct (rc-.7): an owner note is never proof of closure; it is rejected.
    (data / "position_reconciliation.json").write_text(json.dumps(
        {position.position_id: {"note": "owner reconciled (synthetic test)"}}))
    assert prior_open_positions(data, now[0].date()) == [f"2026-09-28:{position.position_id}"]
    from app.engine.live_safety import validate_reconciliation
    assert validate_reconciliation(data)[1] == {position.position_id: "MISSING_STATUS"}
    # Durable evidence resolves it: the position's CLOSED transition in a later journal.
    import csv
    from dataclasses import replace as _replace
    from app.storage.position_codec import encode
    closed = _replace(position, is_open=False, remaining_quantity=0)
    later = data / "2026-09-29"
    later.mkdir(exist_ok=True)
    with open(later / "position_state.csv", "w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([("position_id", "state_json"), (position.position_id, encode(closed))])
    assert prior_open_positions(data, now[0].date()) == []


@pytest.mark.parametrize("prior", [
    "not json", json.dumps({"state": "UNRESOLVED"}),
    json.dumps({"state": "ARMED", "started_at": "2026-09-27T10:00:00"}),    # naive timestamp
])
def test_unprovable_markers_refuse_the_start(tmp_path, monkeypatch, prior):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    path = runner.settings.storage.data_path() / "safety_session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prior)
    with pytest.raises(BrokerError):
        LiveSafety(runner)
    assert path.read_text() == prior                                  # evidence preserved


def test_earlier_day_unresolved_marker_starts_with_entries_blocked(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    path = runner.settings.storage.data_path() / "safety_session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"state": "UNRESOLVED", "reasons": ["POSITION_STILL_OPEN"],
                                "started_at": (now[0] - timedelta(days=1)).isoformat()}))
    safety = LiveSafety(runner, interval=.02)
    try:
        assert "PRIOR_SESSION_UNRESOLVED" in safety.entry_blocks(runner.engine.last_snapshot)
        assert list(path.parent.glob("safety_session.unclean-2026-09-27-*.json"))
    finally:
        safety.close()


# ------------------------------------------------------------------ P0-C restored monitoring
def test_restored_position_with_fresh_quotes_is_verified(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    safety = LiveSafety(runner, interval=.02)
    try:
        assert safety.restored_position_id == runner.engine.position.position_id
        eventually(lambda: safety.status()["monitoring"] == "VERIFIED")
        status = safety.status()
        assert status["healthy"] and status["restored_position_unverified"] is None
        assert status["stop_evaluations"] > 0 and status["last_stop_evaluation_at"]
        assert "RESTORED_POSITION_MONITORING_UNVERIFIED" not in safety.entry_blocks(runner.engine.last_snapshot)
    finally:
        safety.close()


def test_restored_position_with_missing_quotes_is_degraded_and_preserved(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    position = runner.engine.position
    now[0] += timedelta(minutes=10)                                   # every quote is now stale
    safety = LiveSafety(runner, interval=.02)
    try:
        eventually(lambda: safety.checked >= 5)
        status = safety.status()
        assert not status["healthy"] and status["monitoring"] == "NOT_READY"
        assert status["stop_evaluations"] == 0 and status["last_stop_evaluation_at"] is None
        assert status["reason"] == "UNDERLYING_STALE_POSITION_PRESERVED"
        blocks = safety.entry_blocks(runner.engine.last_snapshot)
        assert "RESTORED_POSITION_MONITORING_UNVERIFIED" in blocks and "POSITION_MONITOR_NOT_RESPONSIVE" in blocks
        assert runner.engine.position is position and position.is_open
    finally:
        safety.close()


def test_restored_position_with_only_a_spot_quote_stays_unverified(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    now[0] += timedelta(minutes=10)
    from app.market_data.models import Tick
    runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, now[0], runner.engine.position.entry_spot))
    safety = LiveSafety(runner, interval=.02)
    try:
        eventually(lambda: safety.stop_evaluations >= 3)              # spot stops do run
        assert safety.reason == "OPTION_STALE_NO_EXIT_VALUATION" and not safety.status()["healthy"]
        assert safety.restored_position_id is not None
    finally:
        safety.close()


def test_unknown_contract_is_unverified_but_spot_stop_still_protects(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    position = runner.engine.position
    position.contract = replace(position.contract, expiry="2026-09-01")   # already expired
    safety = LiveSafety(runner, interval=.02)
    try:
        eventually(lambda: safety.reason == "CONTRACT_IDENTITY_UNVERIFIED")
        assert not safety.status()["healthy"] and safety.restored_position_id
        quotes(position.plan.stop - 10, 1)
        eventually(lambda: runner.engine.position is None)
        assert runner.engine.closed_positions[0].exit_premium is None  # no premium from an unverified contract
    finally:
        safety.close()


def test_false_heartbeat_and_dead_worker_are_never_healthy(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    runner.monitor_position = lambda: None                            # returns, evaluates nothing
    safety = LiveSafety(runner, interval=.02)
    try:
        eventually(lambda: safety.checked >= 5)
        status = safety.status()
        assert not status["healthy"] and status["monitoring"] == "NOT_READY" and status["lag_seconds"] is None
        assert "POSITION_MONITOR_NOT_RESPONSIVE" in safety.entry_blocks(runner.engine.last_snapshot)
        safety.stop.set()
        safety.worker.join(2)                                         # the thread is gone
        status = safety.status()
        assert not status["worker_alive"] and status["monitoring"] == "STOPPED" and not status["healthy"]
        assert "POSITION_MONITOR_WORKER_DEAD" in safety.entry_blocks(runner.engine.last_snapshot)
    finally:
        safety.close()


# ------------------------------------------------------------------ operator pause and concurrency
def test_operator_pause_blocks_entries_but_not_exits(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    data = runner.settings.storage.data_path()
    data.mkdir(parents=True, exist_ok=True)
    (data / "PAUSE_ENTRIES").write_text("owner pause")
    safety = LiveSafety(runner, interval=.02)
    try:
        assert "OPERATOR_ENTRY_PAUSE" in safety.entry_blocks(runner.engine.last_snapshot)
        quotes(runner.engine.position.plan.stop - 10, 1)
        eventually(lambda: runner.engine.position is None)            # monitoring unaffected
        (data / "PAUSE_ENTRIES").unlink()                              # the poller sees it within ~1 s
        eventually(lambda: "OPERATOR_ENTRY_PAUSE" not in safety.entry_blocks(runner.engine.last_snapshot))
        (data / "PAUSE_ENTRIES").write_text("paused again")
        eventually(lambda: "OPERATOR_ENTRY_PAUSE" in safety.entry_blocks(runner.engine.last_snapshot))
        safety._controls_seen = time.monotonic() - 10                  # poller stuck on a hung disk
        assert "OPERATOR_CONTROLS_UNREADABLE" in safety.entry_blocks(runner.engine.last_snapshot)
    finally:
        safety.close()


def test_concurrent_entry_attempts_and_exits_keep_one_ordered_lifecycle(tmp_path):
    engine, _, raw = make_engine(tmp_path)
    engine.journal = journal = BoundedJournal(raw)
    inputs = inputs_for(uptrend_candles())
    stop = threading.Event()
    errors = []

    def entries():
        while not stop.is_set():
            try:
                engine.run_cycle(inputs)
            except Exception as error:                               # pragma: no cover - recorded
                errors.append(error)

    def exits():
        while not stop.is_set():
            position, snapshot = engine.position, engine.last_snapshot
            if position is not None and snapshot is not None:
                engine.monitor_price(snapshot.timestamp, position.plan.stop - 10, 1)
    threads = [threading.Thread(target=entries), threading.Thread(target=exits)]
    for thread in threads:
        thread.start()
    try:
        eventually(lambda: len(engine.closed_positions) >= 1, timeout=10)
        time.sleep(.3)
    finally:
        stop.set()
        for thread in threads:
            thread.join(10)
        journal.close(10)
    assert errors == []
    rows = raw.store.read("position_state.csv")
    for position_id in {r["position_id"] for r in rows}:
        sequence = states(raw, position_id)
        assert sequence.count(False) <= 1 and (False not in sequence or sequence[-1] is False)
        assert sequence[0] is True                                   # OPEN precedes its CLOSED
    assert engine.risk.state.trades_taken == len(engine.closed_positions)
    assert journal.unresolved() == [] and journal.emergency == ""
