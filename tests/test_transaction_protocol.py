"""Paper entry/exit transaction protocol (recoverable policy), owner-approved 22 Oct.

Invariants:
  T1 a paper position is reported OPENED only after its OPEN transition is durable;
  T2 an entry or exit notice is delivered only after its transition is durable;
  T3 after a hard kill at any point, a restart (same day) restores and monitors
     every durable position, never announces an uncommitted entry, never resends
     an ambiguous send, reconciles the trade ledger, and keeps entries closed
     until the restored state is verified on fresh data.
Synthetic fixtures; real child processes are killed for T3. No network.
"""
from dataclasses import replace
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import app.alerts.outbox as outbox_module
from app.market_data.models import Decision, Tick
from tests.hardkill_child import build, sent_subjects
from tests.test_oct21_incident_safety import eventually

ROOT = Path(__file__).resolve().parents[1]


def records(env):
    folder = env.runner.settings.storage.data_path() / "alert_outbox"
    from app.alerts.outbox import _read
    return [_read(p) for p in folder.glob("*.json")]


def events(env):
    return env.runner.journal.target.store.read("system_events.csv")


def fresh_quotes(env):
    runner, now = env.runner, env.now[0]
    position = runner.engine.position
    runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, now, env.inputs.spot))
    if position is not None:
        runner.state.on_tick(Tick(position.contract.instrument_key, now, position.entry_premium,
                                  bid_price=position.entry_premium))


def ready(env):
    eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED"), timeout=5)


# --------------------------------------------------------------- T1 / T2 in process
def test_entry_reported_and_announced_only_after_durable_commit(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        journal = env.runner.journal
        order = []
        original = journal.target.write_paper_trade
        def traced(position):
            ok = original(position)
            order.append(("DURABLE", time.monotonic()))
            return ok
        journal.target.write_paper_trade = traced
        result = env.runner.engine.run_cycle(env.inputs)
        reported = time.monotonic()
        assert result.decision in (Decision.BUY_CALL_ALERT, Decision.BUY_PUT_ALERT) and result.alert_sent
        assert order and order[0][1] <= reported                 # T1
        eventually(lambda: bool(sent_subjects(tmp_path)))
        # DELIVERED is written after the (fake) SMTP returns: wait for it (same assertion).
        eventually(lambda: [r["state"] for r in records(env) if r.get("kind") == "ENTRY"] == ["DELIVERED"], timeout=5)
        entry = [r for r in records(env) if r.get("kind") == "ENTRY"]
        assert len(entry) == 1 and entry[0]["state"] == "DELIVERED"
        assert entry[0]["commit"]["position_id"] == env.runner.engine.position.position_id
        assert entry[0]["released_at"] >= entry[0]["created_at"]
        assert any(e["event"] == "COMMITTED" for e in events(env))
    finally:
        env.safety.close()


def test_stalled_commit_is_not_reported_opened_and_notice_waits(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        journal = env.runner.journal
        original = journal.target.write_paper_trade
        journal.target.write_paper_trade = lambda p: (gate.wait(30), original(p))[1]
        result = env.runner.engine.run_cycle(env.inputs)
        position = env.runner.engine.position
        assert position is not None and position.is_open        # monitored meanwhile
        assert not result.alert_sent
        assert any(n.startswith("ENTRY_COMMIT_UNCONFIRMED") for n in result.notes)
        time.sleep(.5)
        assert sent_subjects(tmp_path) == []                       # T2
        blocks = env.safety.entry_blocks(env.runner.engine.build_snapshot(env.inputs))
        assert "POSITION_PERSISTENCE_UNCONFIRMED" in blocks
        assert env.safety.stop_evaluations > 0 or env.safety.checked > 0
        gate.set()
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=6)
        assert not journal.unresolved()
    finally:
        gate.set()
        env.safety.close()


def test_exit_notice_waits_for_durable_close_and_follows_the_entry(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent
        eventually(lambda: len(sent_subjects(tmp_path)) == 1)
        journal = env.runner.journal
        original = journal.target.write_paper_trade
        journal.target.write_paper_trade = lambda p: (gate.wait(30), original(p))[1]
        position = env.runner.engine.position
        env.runner.state.on_tick(Tick(env.runner.settings.instruments.underlying_key, env.now[0],
                                      position.plan.stop - 10))
        env.runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))
        eventually(lambda: env.runner.engine.position is None)  # risk worker exited (memory)
        time.sleep(.5)
        assert len(sent_subjects(tmp_path)) == 1                   # exit notice HELD
        assert [r["state"] for r in records(env) if r.get("kind") == "EXIT"] == ["HELD"]
        gate.set()
        eventually(lambda: len(sent_subjects(tmp_path)) == 2, timeout=6)
        subjects = sent_subjects(tmp_path)
        assert "SETUP" in subjects[0].upper() and "SETUP" not in subjects[1].upper()
    finally:
        gate.set()
        env.safety.close()


def test_entry_exit_race_during_commit_wait_keeps_order_and_closes_once(tmp_path, monkeypatch):
    """The stop is breached while the entry's commit is still in flight."""
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        journal = env.runner.journal
        original = journal.target.write_paper_trade
        journal.target.write_paper_trade = lambda p: (gate.wait(30), original(p))[1]
        breached = threading.Event()
        def breach():
            eventually(lambda: env.runner.engine.position is not None)
            position = env.runner.engine.position
            env.runner.state.on_tick(Tick(env.runner.settings.instruments.underlying_key, env.now[0],
                                          position.plan.stop - 10))
            env.runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))
            breached.set()
        thread = threading.Thread(target=breach)
        thread.start()
        env.runner.engine.run_cycle(env.inputs)
        thread.join(5)
        eventually(lambda: env.runner.engine.position is None)
        assert len(env.runner.engine.closed_positions) == 1
        assert sent_subjects(tmp_path) == []
        gate.set()
        eventually(lambda: len(sent_subjects(tmp_path)) == 2, timeout=8)
        subjects = sent_subjects(tmp_path)
        assert "SETUP" in subjects[0].upper()                      # entry announced before exit
        statuses = [t["status"] for t in journal.transitions.values()]
        assert statuses.count("CLOSED") == 1 and all(t["persistence"] == "DURABLE"
                                                     for t in journal.transitions.values())
    finally:
        gate.set()
        env.safety.close()


def test_failed_send_is_retried_and_sending_never_is(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox_module, "RETRY_DELAYS", (.2, .2, .2))
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        outcomes = iter([False, True])
        notifier = env.runner.alerts.notifiers[0]
        original = notifier.send
        from app.alerts.base import DeliveryResult
        notifier.send = lambda s, b: original(s, b) if next(outcomes, True) else DeliveryResult("email", False, 3, "x")
        env.runner.alerts.notify("OPS retry", "body")
        eventually(lambda: any(r.get("retries") == 1 and r["state"] == "DELIVERED" for r in records(env)), timeout=6)
        assert sent_subjects(tmp_path) == ["OPS retry"]
    finally:
        env.safety.close()


def test_ledger_reconciliation_is_append_only_and_idempotent(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        env.runner.engine.run_cycle(env.inputs)
        eventually(lambda: not env.runner.journal.unresolved())
    finally:
        env.safety.close()
    store = env.runner.journal.target.store
    path = store.path("paper_trades.csv")
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")   # drop the OPEN row (kill between appends)
    for attempt in range(2):
        mp = pytest.MonkeyPatch()
        again = build(tmp_path, 5 + attempt, mp, restore=True)
        try:
            assert again.safety.journal_reconciled == ([f"{again.runner.engine.position.position_id}:OPEN"]
                                                       if attempt == 0 else [])
        finally:
            again.safety.close()
            mp.undo()


# ------------------------------------------------------------------ T3 hard kill
def kill_child(root, point):
    proc = subprocess.run([sys.executable, "-m", "tests.hardkill_child", str(root), point],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 9, (point, proc.returncode, proc.stdout[-500:], proc.stderr[-2000:])
    return proc.stdout


def restart(root, monkeypatch):
    env = build(root, 30, monkeypatch, restore=True)
    assert env.safety.same_day_recovery                            # not refused
    return env


def verify_no_entry_committed(env, root):
    assert env.runner.engine.position is None
    entry = [r for r in records(env) if r.get("kind") == "ENTRY"]
    assert entry and all(r["state"] == "WITHDRAWN" for r in entry)
    assert entry[0]["withdrawn_reason"] in ("NOT_COMMITTED_BEFORE_RESTART", "ENTRY_NOT_AUTHORIZED")
    snapshot = env.runner.engine.build_snapshot(env.inputs)
    fresh_quotes(env)
    eventually(lambda: env.safety.same_day_verified)
    assert "SAME_DAY_RECOVERY_UNVERIFIED" not in env.safety.entry_blocks(snapshot)
    time.sleep(.3)
    assert sent_subjects(root) == []                               # never announced
    # Normal paper trading resumes: a fresh valid entry opens and is announced after commit.
    env.inputs = replace(env.inputs, now=env.now[0])
    result = env.runner.engine.run_cycle(env.inputs)
    assert result.decision in (Decision.BUY_CALL_ALERT, Decision.BUY_PUT_ALERT), result.notes
    eventually(lambda: len(sent_subjects(root)) == 1)


def verify_committed_entry_restored(env, root, already_sent):
    position = env.runner.engine.position
    assert position is not None and position.is_open
    snapshot = env.runner.engine.build_snapshot(env.inputs)
    blocks = env.safety.entry_blocks(snapshot)
    assert "SAME_DAY_RECOVERY_UNVERIFIED" in blocks and "RESTORED_POSITION_MONITORING_UNVERIFIED" in blocks
    env.runner.engine.last_snapshot = snapshot
    fresh_quotes(env)
    eventually(lambda: env.safety.same_day_verified and env.safety.status()["monitoring"] == "VERIFIED")
    eventually(lambda: sum("SETUP" in s.upper() for s in sent_subjects(root)) == 1, timeout=6)
    if not already_sent:
        assert any(s.startswith("[DELAYED") for s in sent_subjects(root))
    trades = env.runner.journal.target.store.read("paper_trades.csv")
    assert trades and trades[-1]["position_id"] == position.position_id and trades[-1]["status"] == "OPEN"


@pytest.mark.parametrize("point", ["after_intent", "before_open_write"])
def test_hard_kill_before_commit_never_announces_and_recovers(tmp_path, monkeypatch, point):
    kill_child(tmp_path, point)
    env = restart(tmp_path, monkeypatch)
    try:
        verify_no_entry_committed(env, tmp_path)
    finally:
        env.safety.close()


@pytest.mark.parametrize("point", ["between_state_and_row", "after_commit_before_release"])
def test_hard_kill_after_commit_restores_monitors_and_announces_late(tmp_path, monkeypatch, point):
    kill_child(tmp_path, point)
    env = restart(tmp_path, monkeypatch)
    try:
        if point == "between_state_and_row":
            assert env.safety.journal_reconciled == [f"{env.runner.engine.position.position_id}:OPEN"]
        verify_committed_entry_restored(env, tmp_path, already_sent=False)
    finally:
        env.safety.close()


def test_hard_kill_mid_send_blocks_until_owner_acknowledges(tmp_path, monkeypatch):
    kill_child(tmp_path, "mid_send")
    env = restart(tmp_path, monkeypatch)
    sending = [r["id"] for r in records(env) if r["state"] == "SENDING"]
    try:
        assert sending and env.runner.alerts.fault == "AMBIGUOUS_DELIVERY_AFTER_RESTART"
        assert env.runner.engine.position is not None             # restored and monitored
        fresh_quotes(env)
        env.runner.engine.last_snapshot = env.runner.engine.build_snapshot(env.inputs)
        eventually(lambda: env.safety.status()["monitoring"] == "VERIFIED")
        assert "CRITICAL_IO_UNHEALTHY" in env.safety.entry_blocks(env.runner.engine.last_snapshot)
        time.sleep(.3)
        assert sent_subjects(tmp_path) == []                       # never resent
    finally:
        env.safety.close()
    (env.runner.settings.storage.data_path() / "position_reconciliation.json").write_text(
        json.dumps({"outbox_acknowledged": sending}), encoding="utf-8")
    mp = pytest.MonkeyPatch()
    again = build(tmp_path, 60, mp, restore=True)
    try:
        assert not again.runner.alerts.fault
        assert [r["state"] for r in records(again) if r["id"] in sending] == ["ACKNOWLEDGED"]
        assert sent_subjects(tmp_path) == []
    finally:
        again.safety.close()
        mp.undo()


def test_external_terminate_after_announced_entry_restores_without_duplicate(tmp_path, monkeypatch):
    proc = subprocess.Popen([sys.executable, "-m", "tests.hardkill_child", str(tmp_path), "after_report"],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 90
        line = ""
        while time.monotonic() < deadline and "NOTIFIED" not in line:
            line = proc.stdout.readline()
        assert "NOTIFIED" in line, proc.stderr.read()[-2000:]
    finally:
        proc.kill()                                                # TerminateProcess on Windows
        proc.wait(30)
    env = restart(tmp_path, monkeypatch)
    try:
        verify_committed_entry_restored(env, tmp_path, already_sent=True)
        assert sum("SETUP" in s.upper() for s in sent_subjects(tmp_path)) == 1
    finally:
        env.safety.close()


def test_strict_policy_still_refuses_a_same_day_restart(tmp_path, monkeypatch):
    """The deployed (strict) behaviour is unchanged: same-day unclean marker refuses."""
    from datetime import datetime
    from types import SimpleNamespace as NS
    from app.broker.upstox import BrokerError
    from app.engine.live_safety import LiveSafety
    from app.engine.runner import Runner
    from tests.test_engine import make_engine, settings_for
    kill_child(tmp_path, "after_intent")
    engine, _, journal = make_engine(tmp_path, settings=settings_for(tmp_path))   # strict default
    runner = Runner(engine.settings)
    runner.engine, runner.risk, runner.journal = engine, engine.risk, journal
    runner.store, runner.alerts, runner.analyzer = journal.store, engine.alerts, engine.analyzer
    runner.feed = NS(state=None)
    marker = json.loads((engine.settings.storage.data_path() / "safety_session.json").read_text())
    started = datetime.fromisoformat(marker["started_at"])
    monkeypatch.setattr("app.engine.live_safety.now_ist", lambda: started)
    with pytest.raises(BrokerError):
        LiveSafety(runner)


# ------------------------------------------------------- AI_REQUIRED, end to end
def approval(decision="CALL_SETUP", delay=0.0, raw=None):
    body = raw if raw is not None else json.dumps({
        "decision": decision, "confidence": "HIGH", "supporting_reasons": ["trend"],
        "conflicting_reasons": [], "risk_flags": [], "invalidation_conditions": ["below stop"]})
    def transport(system, payload, config):
        time.sleep(delay)
        return body
    return transport


def test_ai_required_entry_needs_its_own_valid_timely_approval(tmp_path, monkeypatch):
    replies = {"mode": "late"}
    def transport(system, payload, config):
        mode = replies["mode"]
        if mode == "late":
            time.sleep(1.5)                                          # past the 1 s test deadline
        if mode == "invalid":
            return "not json"
        return approval()(system, payload, config)
    env = build(tmp_path, 1, monkeypatch, ai=transport)
    try:
        ready(env)
        assert env.runner.settings.ai.required
        for mode in ("late", "invalid"):
            replies["mode"] = mode
            eventually(env.runner.analyzer.lane.idle, timeout=5)
            result = env.runner.engine.run_cycle(env.inputs)
            assert env.runner.engine.position is None, (mode, result.notes)
            assert result.decision in (Decision.SIGNAL_BLOCKED, Decision.NO_TRADE)
        assert env.runner.analyzer.available()                     # one miss: not latched
        eventually(env.runner.analyzer.lane.idle, timeout=5)
        replies["mode"] = "ok"
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.decision in (Decision.BUY_CALL_ALERT, Decision.BUY_PUT_ALERT), result.notes
        assert result.ai.available and result.ai.raw_valid
        eventually(lambda: len(sent_subjects(tmp_path)) == 1)
    finally:
        env.safety.close()


def test_ai_required_rejection_or_opposite_direction_never_enters(tmp_path, monkeypatch):
    for decision in ("NO_TRADE", "PUT_SETUP"):
        root = tmp_path / decision
        mp = pytest.MonkeyPatch()
        env = build(root, 1, mp, ai=approval(decision))
        try:
            ready(env)
            result = env.runner.engine.run_cycle(env.inputs)
            assert env.runner.engine.position is None, (decision, result.notes)
            time.sleep(.3)
            assert sent_subjects(root) == []
        finally:
            env.safety.close()
            mp.undo()
