"""26 Oct: risk-worker crash (engine-rc-2026-10-23.10). Synthetic fixtures only;
no network, email or broker. Invariants RW1-RW9 and tests T1-T9:
docs/RISK_WORKER_CRASH_2026-10-26.md.

09:23:23 on 26 Oct: during a 2.48 s gap the risk worker called GapProbe.window(),
which iterated a deque the probe's sampler thread (or a GC callback) was appending
to: RuntimeError "deque mutated during iteration" escaped the worker loop and the
thread died for the rest of the session.
"""
from collections import deque
from datetime import datetime, timedelta
import json
from pathlib import Path
import threading
import time

import pytest

from app.market_data.models import Tick
from app.reports.early_alerts import engine_health_check, risk_fault_check
from app.utils.gap_probe import GapProbe
from app.utils.time_utils import IST
from intel.health import PAUSE_STATES, trading_health
from tests.hardkill_child import build
from tests.test_cross_day_exit_recovery_oct24 import as_earlier_day, close, ready
from tests.test_oct21_incident_safety import eventually
from tests.test_position_reconciliation_oct24 import reconciliation, session_left_open

DAY = 86400


class MutatingDeque(deque):
    """Appends to itself while being iterated: exactly what the sampler thread or a
    GC callback did to probe.late at 09:23 (deterministic reproduction)."""

    def __iter__(self):
        for n, item in enumerate(deque.__iter__(self)):
            if n == 0:
                self.append((time.monotonic(), .2))
            yield item


def poison(probe):
    late = MutatingDeque(maxlen=200)
    late.extend((time.monotonic(), .15) for _ in range(5))
    probe.late = late


def hold_lock(env, seconds):
    lock = env.runner.engine.position_lock
    assert lock.acquire(timeout=2)
    try:
        time.sleep(seconds)
    finally:
        lock.release()


def blocks(env):
    return env.safety.entry_blocks(env.runner.engine.build_snapshot(env.inputs))


def fault_file(root):
    return Path(root) / "data" / "risk_worker_fault.json"


def runtime_status(env):
    now = datetime(2026, 10, 27, 11, 0, tzinfo=IST)
    return {"timestamp": now.isoformat(), "running": True, "position_monitor": env.safety.status(),
            "paper_position_open": env.runner._paper_position_open(), "storage_healthy": True,
            "feed": "CONNECTED", "operational_health": env.runner.operational_health()}


def watcher(status, root):
    now = datetime(2026, 10, 27, 11, 0, tzinfo=IST)
    streak = {}
    engine_health_check(status, now, streak)
    return engine_health_check(status, now, streak) + risk_fault_check(Path(root) / "data", now)


def dashboard_state(status):
    import scripts.agent_dashboard as dash
    from app.config.settings import load_settings
    session = {"state": "ONLINE", "position_monitor": status["position_monitor"],
               "operational_health": status["operational_health"]}
    graph = dash.lineage(load_settings(), {"session": session, "agents": []},
                         {"collector": {"state": "CLOSED"}, "sources": []})
    return {n["id"]: n for n in graph["trading"]["nodes"]}["position_risk"]["state"]


class Once:
    """position_lock.acquire that raises `error` once (an unexpected iteration error)."""

    def __init__(self, lock, error):
        self.lock, self.error, self.fired = lock, error, threading.Event()

    def __getattr__(self, name):
        return getattr(self.lock, name)

    def acquire(self, *args, **kwargs):
        if not self.fired.is_set() and threading.current_thread().name == "position-risk":
            self.fired.set()
            raise self.error
        return self.lock.acquire(*args, **kwargs)

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def open_position(env):
    assert env.runner.engine.run_cycle(env.inputs).alert_sent
    eventually(lambda: not env.runner.journal.unresolved())
    return env.runner.engine.position


def fresh_quotes(env, position, premium=None):
    runner = env.runner
    runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, env.now[0], position.entry_spot))
    premium = position.entry_premium if premium is None else premium
    runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], premium, bid_price=premium))


# ------------------------------------------------------- T1 26 Oct reproduction
def test_oct26_gap_probe_race_no_longer_kills_the_risk_worker(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        poison(env.safety.probe)
        hold_lock(env, 2.6)                                    # a real >2 s gap, as at 09:23:23
        eventually(lambda: env.safety.status()["recent_gaps"], timeout=5)
        status = env.safety.status()
        # rc-.9: the thread is dead here (worker_alive False, monitoring STOPPED).
        assert status["worker_alive"] is True
        gap = status["recent_gaps"][-1]
        assert gap["seconds"] > 2 and gap["flat"] is True and gap.get("probe_error") == "RuntimeError"
        assert "POSITION_MONITOR_GAP_RECENT" in blocks(env)   # gap rules unchanged (flat hold)
        assert status["risk_worker_fault"] is None             # handled diagnostics, not a fault
        eventually(lambda: env.safety.status()["monitoring"] == "FLAT", timeout=5)
    finally:
        close(env, monkeypatch)


# --------------------------------------------- T2 window() timing and exceptions
def test_gap_probe_window_is_exact_and_never_raises_under_concurrent_appends(tmp_path):
    probe = GapProbe(tmp_path, lambda: None)
    try:
        base = time.monotonic()
        probe.late.extend([(base + 1, .2), (base + 2, .4), (base + 9, 1.0)])
        probe.pauses.extend([(base + 1.5, 2, .07), (base + 9, 0, .06)])
        evidence = probe.window(base, base + 3)
        assert evidence["sampler_late_count"] == 2 and evidence["sampler_late_max_seconds"] == .4
        assert evidence["gc_pauses"] == [{"generation": 2, "seconds": .07}] and "probe_error" not in evidence
        stop = threading.Event()

        def writer():
            while not stop.is_set():
                probe.late.append((time.monotonic(), .2))
                probe.pauses.append((time.monotonic(), 0, .06))
        threads = [threading.Thread(target=writer) for _ in range(2)]
        for t in threads:
            t.start()
        try:
            for _ in range(2000):
                probe.window(base, time.monotonic())               # must never raise
        finally:
            stop.set()
            for t in threads:
                t.join()
        poison(probe)
        assert probe.window(base, time.monotonic()).get("probe_error") == "RuntimeError"
    finally:
        probe.close()


# ------------------------------------------- T3 unexpected iteration error, FLAT
def test_iteration_error_while_flat_is_a_persisted_critical_fault(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        engine = env.runner.engine
        once = Once(engine.position_lock, RuntimeError("injected iteration error"))
        monkeypatch.setattr(engine, "position_lock", once)
        eventually(once.fired.is_set)
        eventually(lambda: fault_file(tmp_path).exists(), timeout=5)
        status = env.safety.status()
        fault = status["risk_worker_fault"]
        assert status["worker_alive"] is True and status["healthy"] is False
        assert fault["state"] == "OPEN" and fault["cause"] == "RISK_WORKER_EXCEPTION"
        assert "RuntimeError: injected iteration error" in fault["exception"]
        assert fault["exposure_at_fault"]["state"] == "FLAT"
        assert json.loads(fault_file(tmp_path).read_text(encoding="utf-8"))["id"] == fault["id"]
        assert "RISK_WORKER_FAULT_UNRESOLVED" in blocks(env)
        snapshot = runtime_status(env)
        health = snapshot["operational_health"]
        assert health["healthy"] is False and "position_risk" in health["unhealthy"]
        assert health["subsystems"]["position_risk"]["fault"] == fault["id"]
        keys = [a["key"] for a in watcher(snapshot, tmp_path)]
        assert "ops:risk_worker" in keys and f"ops:risk_worker_fault:{fault['id']}" in keys
        assert dashboard_state(snapshot) == "FAULTED"
        time.sleep(1.0)                                          # never cleared within the run
        assert env.safety.status()["risk_worker_fault"]["state"] == "OPEN"
        assert "RISK_WORKER_FAULT_UNRESOLVED" in blocks(env)
    finally:
        close(env, monkeypatch)


# ------------------------------------- T4 unexpected iteration error, OPEN position
def test_iteration_error_while_open_keeps_evaluating_stops(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        position = open_position(env)
        fresh_quotes(env, position)
        eventually(lambda: env.safety.status()["exposure"]["state"] == "OPEN_MONITORED", timeout=5)
        engine = env.runner.engine
        once = Once(engine.position_lock, RuntimeError("injected iteration error"))
        monkeypatch.setattr(engine, "position_lock", once)
        eventually(once.fired.is_set)
        before = env.safety.stop_evaluations
        fresh_quotes(env, position)
        eventually(lambda: env.safety.stop_evaluations > before, timeout=5)    # stops still run
        exposure = env.safety.status()["exposure"]
        assert exposure["state"] == "OPEN_UNVERIFIED" and exposure["cause"] == "RISK_WORKER_EXCEPTION"
        # The fault records the OPEN position it happened with (MONITORED or, if the last
        # stop check was momentarily stale under load, UNVERIFIED: recorded as seen).
        seen = env.safety.status()["risk_worker_fault"]["exposure_at_fault"]
        assert seen["state"] in ("OPEN_MONITORED", "OPEN_UNVERIFIED") and seen["positions"] == [position.position_id]
        # The stop is still enforced by the worker that kept running.
        env.runner.state.on_tick(Tick(env.runner.settings.instruments.underlying_key, env.now[0],
                                      position.plan.stop - 10))
        env.runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))
        eventually(lambda: engine.position is None or not engine.position.is_open, timeout=5)
        assert env.safety.status()["risk_worker_fault"]["state"] == "OPEN"
    finally:
        close(env, monkeypatch)


# ---------------------------------------------------- T5 thread death, OPEN
class WorkerKilled(BaseException):
    """Not an Exception: escapes every `except Exception` and ends the thread."""


def test_worker_death_while_open_never_reads_as_protected(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        position = open_position(env)
        fresh_quotes(env, position)
        eventually(lambda: env.safety.status()["exposure"]["state"] == "OPEN_MONITORED", timeout=5)
        engine = env.runner.engine
        once = Once(engine.position_lock, WorkerKilled())
        monkeypatch.setattr(engine, "position_lock", once)
        eventually(lambda: not env.safety.worker.is_alive(), timeout=5)
        status = env.safety.status()
        assert status["monitoring"] == "STOPPED" and status["healthy"] is False
        assert status["exposure"]["state"] == "OPEN_UNVERIFIED" and status["exposure"]["cause"] == "RISK_WORKER_DEAD"
        assert env.runner._paper_position_open() is True
        eventually(lambda: fault_file(tmp_path).exists(), timeout=5)
        fault = env.safety.status()["risk_worker_fault"]
        assert fault["cause"] == "RISK_WORKER_DIED" and fault["exposure_at_fault"]["positions"] == [position.position_id]
        assert "RISK_WORKER_FAULT_UNRESOLVED" in blocks(env) and "POSITION_MONITOR_WORKER_DEAD" in blocks(env)
        alerts = {a["key"]: a for a in watcher(runtime_status(env), tmp_path)}
        assert position.position_id in alerts["ops:risk_worker"]["body"]
        assert "OPEN" in alerts[f"ops:risk_worker_fault:{fault['id']}"]["body"]
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------------ T6 restart recovery
def test_fault_needs_exact_owner_acknowledgement_across_restarts(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        once = Once(env.runner.engine.position_lock, RuntimeError("injected"))
        monkeypatch.setattr(env.runner.engine, "position_lock", once)
        eventually(lambda: fault_file(tmp_path).exists(), timeout=5)
        fault_id = env.safety.status()["risk_worker_fault"]["id"]
    finally:
        close(env, monkeypatch)
        monkeypatch.undo()
    marker = json.loads((tmp_path / "data" / "safety_session.json").read_text(encoding="utf-8"))
    assert marker["risk_worker_fault"]["id"] == fault_id and "RISK_WORKER_FAULT_UNRESOLVED" in marker["reasons"]
    acks = [None, {"risk_worker_faults_acknowledged": ["rwf-0000000000000000"]},
            {"risk_worker_faults_acknowledged": "yes"}, "marker-only",
            {"risk_worker_faults_acknowledged": [fault_id]}]
    for n, ack in enumerate(acks):
        if ack == "marker-only":
            fault_file(tmp_path).unlink()                       # the marker copy still carries it
            (tmp_path / "data" / "position_reconciliation.json").unlink(missing_ok=True)
        elif ack is not None:
            reconciliation(tmp_path, ack)
        if n == 4:                                              # marker-only start rewrote the file
            assert fault_file(tmp_path).exists()
        env = build(tmp_path, 1 + (n + 1) * DAY, monkeypatch)
        try:
            ready(env)
            status = env.safety.status()
            if n < 4:
                assert status["risk_worker_fault"]["id"] == fault_id and status["risk_worker_fault"]["state"] == "OPEN"
                assert status["worker_alive"] is True and status["healthy"] is False     # restart clears nothing
                assert "RISK_WORKER_FAULT_UNRESOLVED" in blocks(env)
                if n == 2:
                    assert status["invalid_reconciliation"]["risk_worker_faults_acknowledged"] == "MALFORMED"
            else:
                assert status["risk_worker_fault"]["state"] == "RESOLVED"
                assert status["risk_worker_fault"]["resolution"] == "OWNER_ACKNOWLEDGED"
                assert "RISK_WORKER_FAULT_UNRESOLVED" not in blocks(env)
                on_disk = json.loads(fault_file(tmp_path).read_text(encoding="utf-8"))
                assert on_disk["state"] == "RESOLVED"
        finally:
            close(env, monkeypatch)
            monkeypatch.undo()


def test_unreadable_fault_record_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(parents=True)
    fault_file(tmp_path).write_text("{torn", encoding="utf-8")
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        fault = env.safety.status()["risk_worker_fault"]
        assert fault["state"] == "OPEN" and fault["cause"] == "FAULT_RECORD_UNREADABLE"
        assert fault["id"].startswith("rwf-unreadable-") and "RISK_WORKER_FAULT_UNRESOLVED" in blocks(env)
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------- T7 collector independence
def _status(path, now, **monitor):
    path.write_text(json.dumps({"timestamp": now.isoformat(), "running": True, "storage_healthy": True,
                                "feed": "CONNECTED", "position_monitor": monitor}), encoding="utf-8")


def test_failed_risk_worker_does_not_pause_the_collector(tmp_path):
    now = datetime(2026, 10, 27, 11, 0, tzinfo=IST)
    path = tmp_path / "runtime_status.json"
    _status(path, now, healthy=False, worker_alive=False, monitoring="STOPPED")
    state, why = trading_health(path, now)
    assert state == "RISK_FAULT" and state not in PAUSE_STATES and "risk worker" in why
    _status(path, now, healthy=False, worker_alive=True,
            risk_worker_fault={"state": "OPEN", "id": "rwf-1"})
    assert trading_health(path, now)[0] == "RISK_FAULT"
    _status(path, now, healthy=False, worker_alive=True, monitoring="DEGRADED")
    assert trading_health(path, now)[0] == "UNHEALTHY"                # possible contention: still pauses
    _status(path, now, healthy=True, worker_alive=True)
    assert trading_health(path, now)[0] == "HEALTHY"


# -------------------------------------------- T8 the 26 Oct close marker, next start
OCT26_MARKER = {"closed_at": "2026-10-26T15:40:10.623844+05:30", "exposure_unresolved": False,
                "notifications": {"drained": True, "faulted": True, "send_in_progress": False,
                                  "storage_fault": None, "unfinished_notifications": 0},
                "open_position_id": None,
                "reasons": ["JOURNAL_FAULTED", "OUTBOX_FAULTED", "REPORTS_FAULTED", "ANALYZER_FAULTED"],
                "started_at": "2026-10-26T09:05:13.080131+05:30", "state": "UNRESOLVED",
                "unresolved_transitions": []}


def oct26_marker(root):
    """The exact 26 Oct marker, dated one fixture day earlier (the fixture day is 28 Sep)."""
    marker = dict(OCT26_MARKER, started_at="2026-09-25T09:05:13.080131+05:30",
                  closed_at="2026-09-25T15:40:10.623844+05:30")
    (Path(root) / "data" / "safety_session.json").write_text(json.dumps(marker), encoding="utf-8")


def test_oct26_marker_flat_next_day_starts_without_false_block(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(parents=True)
    oct26_marker(tmp_path)
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        status = env.safety.status()
        assert status["prior_session"]["state"] == "UNRESOLVED" and status["startup_blocks"] == []
        assert status["exposure"]["state"] == "FLAT" and blocks(env) == []
    finally:
        close(env, monkeypatch)


def test_oct26_marker_never_conceals_an_open_journal_position(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    oct26_marker(tmp_path)                                      # says no exposure, no open position
    env = build(tmp_path, 1, monkeypatch)
    try:
        eventually(lambda: env.safety.status()["checks"] >= 3, timeout=5)
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in env.safety.status()["startup_blocks"]
        assert env.runner.engine.position.position_id == position_id      # restored for monitoring
        assert env.safety.status()["exposure"]["state"] in ("OPEN_UNVERIFIED", "OPEN_MONITORED")
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in blocks(env)
    finally:
        close(env, monkeypatch)


# --------------------------------------------------- T9 stop-check latency
def test_stale_stop_checks_never_read_as_protected(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        position = open_position(env)
        fresh_quotes(env, position)
        eventually(lambda: env.safety.status()["exposure"]["state"] == "OPEN_MONITORED", timeout=5)
        # Deterministic: the worker cannot refresh last_check while the lock is held.
        lock = env.runner.engine.position_lock
        assert lock.acquire(timeout=2)
        try:
            env.safety.last_check = time.monotonic() - 2.5           # last stop check 2.5 s old
            stale = env.safety.exposure()
            reason = env.safety.reason                                # cannot change while locked
        finally:
            lock.release()
        # An existing non-OK reason (e.g. quotes aged under load) takes precedence as the cause.
        assert stale["state"] == "OPEN_UNVERIFIED"
        assert stale["cause"] == ("STOP_EVALUATION_STALE" if reason == "OK" else reason)
        # A real 2.5 s stall: never protected at any point; the existing gap rule latches.
        held, release = threading.Event(), threading.Event()

        def stall():
            with lock:
                held.set()
                release.wait(5)
        holder = threading.Thread(target=stall)
        holder.start()
        assert held.wait(2)
        stalled_at = time.monotonic()
        late = []
        while time.monotonic() - stalled_at < 2.6:
            exposure = env.safety.exposure()
            if time.monotonic() - stalled_at > 2.15:              # last stop check now > 2 s old
                late.append(exposure)
            time.sleep(.05)
        release.set()
        holder.join()
        # Never protected during the stall, always with a named cause (stale stop check,
        # the gap latch, or an existing non-OK data reason).
        assert late and all(e["state"] == "OPEN_UNVERIFIED" and e["cause"] for e in late), late
        eventually(lambda: env.safety.status()["recent_gaps"], timeout=5)
        assert env.safety.status()["exposure"]["state"] == "OPEN_UNVERIFIED"   # gap with exposure latches
    finally:
        close(env, monkeypatch)
