"""24 Oct: notification-state fixes for Codex's review (SR1 send claim, SR2 release
bookkeeping). Synthetic fixtures only; no network, email or broker.

SR1: a PENDING -> SENDING claim that completes after its caller's deadline is
still sent, exactly once. Under the recoverable policy a durable pre-send stamp
(smtp_started_at) separates "never reached SMTP" (safe to requeue after a crash)
from "SMTP may have run" (ambiguous: never resent, owner acknowledges).
SR2: an entry notice counts toward the undelivered-entry backlog from the moment
its commit is durable, whether or not the HELD -> PENDING write completes in time.
"""
import json
import threading
import time
import uuid

import pytest

from app.alerts.outbox import SEND_PROTOCOL
from tests.hardkill_child import build, sent_subjects
from tests.test_oct21_incident_safety import eventually


def ready(env):
    eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED"), timeout=5)


def records(env):
    from app.alerts.outbox import _read
    return [_read(p) for p in env.runner.alerts.root.glob("*.json")]


def close(env, monkeypatch, drain=.5):
    monkeypatch.setattr("app.engine.live_safety.NOTIFY_DRAIN_SECONDS", drain)
    env.safety.close()


# ------------------------------------------------------------------ SR1: claim
@pytest.mark.parametrize("delay", [.19, .21, .35])
def test_claim_completing_around_the_deadline_is_sent_exactly_once(tmp_path, monkeypatch, delay):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        transition = alerts._transition

        def slow(path, expected, changes):
            if changes.get("state") == "SENDING":
                time.sleep(delay)
            return transition(path, expected, changes)
        monkeypatch.setattr(alerts, "_transition", slow)
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent and env.runner.engine.position.is_open
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        time.sleep(1)
        assert len(sent_subjects(tmp_path)) == 1                          # never twice
        entry = [r for r in records(env) if r.get("kind") == "ENTRY"][0]
        assert entry["state"] == "DELIVERED" and entry["send_protocol"] == SEND_PROTOCOL
        assert entry["smtp_started_at"] >= entry["released_at"] >= entry["created_at"]
        assert not alerts.entry_backlog() and not alerts.claimed
    finally:
        close(env, monkeypatch)


def test_claim_write_failure_sends_nothing_until_storage_recovers(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        transition = alerts._transition
        broken = {"on": True}

        def failing(path, expected, changes):
            if changes.get("state") == "SENDING" and broken["on"]:
                raise OSError("disk")
            return transition(path, expected, changes)
        monkeypatch.setattr(alerts, "_transition", failing)
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent
        time.sleep(1)
        assert sent_subjects(tmp_path) == []                              # no claim, no SMTP
        assert alerts.io.fault == "IO_FAILED"                             # reported, entries closed
        assert [r["state"] for r in records(env) if r.get("kind") == "ENTRY"] == ["PENDING"]
        broken["on"] = False
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        time.sleep(.5)
        assert len(sent_subjects(tmp_path)) == 1
    finally:
        close(env, monkeypatch)


def test_failed_pre_send_stamp_never_reaches_smtp_and_retries_once(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        transition = alerts._transition
        fail = {"left": 1}

        def stamp_fails_once(path, expected, changes):
            if "smtp_started_at" in changes and fail["left"]:
                fail["left"] -= 1
                return False
            return transition(path, expected, changes)
        monkeypatch.setattr(alerts, "_transition", stamp_fails_once)
        env.runner.engine.run_cycle(env.inputs)
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        time.sleep(.5)
        assert len(sent_subjects(tmp_path)) == 1 and fail["left"] == 0
    finally:
        close(env, monkeypatch)


def test_saturated_storage_queue_refuses_visibly_and_never_duplicates(tmp_path, monkeypatch):
    """Existing contract, unchanged: a notice that cannot be persisted is refused and
    reported (QUEUE_SATURATED closes entries); it is never silently queued or sent twice."""
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        alerts = env.runner.alerts
        for _ in range(alerts.io.capacity):                               # fill the storage lane
            alerts.io.call(lambda: gate.wait(10) or True, .001, None, critical=True, background=True)
        assert alerts.notify("OPS refused", "x") is False
        assert alerts.io.fault == "QUEUE_SATURATED" and alerts.io.dropped >= 1 and not alerts.healthy()
        gate.set()
        eventually(alerts.io.idle, timeout=10)
        alerts.notify("OPS after", "y")      # persisted; returns False while the fault recovers (require_remote)
        eventually(lambda: sent_subjects(tmp_path) == ["OPS after"], timeout=5)
        time.sleep(.5)
        assert sent_subjects(tmp_path) == ["OPS after"]
    finally:
        gate.set()
        close(env, monkeypatch)


# ------------------------------------------------- crash during dispatch, restart
def _leftover(tmp_path, **fields):
    folder = tmp_path / "data" / "alert_outbox"
    folder.mkdir(parents=True, exist_ok=True)
    key = uuid.uuid4().hex
    doc = {"id": key, "subject": f"OPS {fields.pop('name')}", "body": "b", "created_at": time.time(), **fields}
    (folder / f"{key}.json").write_text(json.dumps(doc), encoding="utf-8")
    return key


def test_restart_requeues_only_claims_that_never_reached_smtp(tmp_path, monkeypatch):
    unsent = _leftover(tmp_path, name="claimed-not-sent", state="SENDING", send_protocol=SEND_PROTOCOL)
    started = _leftover(tmp_path, name="smtp-started", state="SENDING", send_protocol=SEND_PROTOCOL,
                        smtp_started_at=time.time())
    legacy = _leftover(tmp_path, name="legacy-sending", state="SENDING")
    env = build(tmp_path, 1, monkeypatch)
    try:
        alerts = env.runner.alerts
        resolutions = {k: v for k, _, v in alerts.restart_resolutions}
        assert resolutions.get(unsent) == "NOT_STARTED_REQUEUED"
        assert started not in resolutions and legacy not in resolutions
        assert alerts.fault == "AMBIGUOUS_DELIVERY_AFTER_RESTART"         # still blocks entries
        eventually(lambda: sent_subjects(tmp_path) == ["OPS claimed-not-sent"], timeout=5)
        time.sleep(.5)
        assert sent_subjects(tmp_path) == ["OPS claimed-not-sent"]        # ambiguous ones never resent
        states = {r["id"]: r["state"] for r in records(env)}
        assert states == {unsent: "DELIVERED", started: "SENDING", legacy: "SENDING"}
    finally:
        close(env, monkeypatch)


def test_restart_recovery_is_idempotent(tmp_path, monkeypatch):
    _leftover(tmp_path, name="claimed-not-sent", state="SENDING", send_protocol=SEND_PROTOCOL)
    env = build(tmp_path, 1, monkeypatch)
    eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
    close(env, monkeypatch)
    env = build(tmp_path, 2, monkeypatch)                                 # second restart
    try:
        time.sleep(1)
        assert sent_subjects(tmp_path) == ["OPS claimed-not-sent"]
        assert env.runner.alerts.restart_resolutions == []
        assert not env.runner.alerts.fault
    finally:
        close(env, monkeypatch)


def test_crash_between_claim_and_stamp_is_recovered_once(tmp_path, monkeypatch):
    """Kill window: claim durable, process dies before the pre-send stamp."""
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    alerts = env.runner.alerts
    monkeypatch.setattr(alerts, "_submit_claimed", lambda: None)          # dies before SMTP
    alerts.notify("OPS crash", "x")
    eventually(lambda: [r["state"] for r in records(env)] == ["SENDING"], timeout=3)
    close(env, monkeypatch, drain=.1)
    assert sent_subjects(tmp_path) == []
    env = build(tmp_path, 2, monkeypatch)
    try:
        eventually(lambda: sent_subjects(tmp_path) == ["OPS crash"], timeout=5)
    finally:
        close(env, monkeypatch)


# ----------------------------------------------------------------- SR2: backlog
def test_late_release_counts_from_commit_and_clears_on_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr("app.alerts.outbox.ENTRY_BACKLOG_SECONDS", .2)
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        transition = alerts._transition

        def slow(path, expected, changes):
            if changes.get("state") == "PENDING" and "released_at" in changes:
                time.sleep(.35)
            return transition(path, expected, changes)
        monkeypatch.setattr(alerts, "_transition", slow)
        env.runner.engine.run_cycle(env.inputs)
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        eventually(lambda: not alerts.entry_backlog() and not alerts.released and not alerts.holds)
    finally:
        close(env, monkeypatch)


def test_prolonged_non_delivery_keeps_the_entry_in_backlog_and_closes_entries(tmp_path, monkeypatch):
    monkeypatch.setattr("app.alerts.outbox.ENTRY_BACKLOG_SECONDS", .3)
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        alerts = env.runner.alerts
        send = alerts.notifiers[0].send
        monkeypatch.setattr(alerts.notifiers[0], "send", lambda s, b: (gate.wait(10), send(s, b))[1])
        env.runner.engine.run_cycle(env.inputs)
        time.sleep(1)
        assert alerts.entry_backlog() and not alerts.healthy()
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "CRITICAL_IO_UNHEALTHY" in env.safety.entry_blocks(snapshot)
        gate.set()
        eventually(lambda: not alerts.entry_backlog(), timeout=5)
    finally:
        gate.set()
        close(env, monkeypatch)


# --------------------------------------------- risk checks never wait on notices
def test_risk_checks_continue_during_slow_claims_and_hung_smtp(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        alerts = env.runner.alerts
        transition = alerts._transition
        monkeypatch.setattr(alerts, "_transition", lambda p, e, c: (time.sleep(.35), transition(p, e, c))[1])
        send = alerts.notifiers[0].send
        monkeypatch.setattr(alerts.notifiers[0], "send", lambda s, b: (gate.wait(10), send(s, b))[1])
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent and env.runner.engine.position.is_open
        before = env.safety.stop_evaluations
        time.sleep(2)
        status = env.safety.status()
        assert env.safety.stop_evaluations - before >= 10                 # stops evaluated meanwhile
        assert status["max_check_interval_seconds"] < 1.0
    finally:
        gate.set()
        close(env, monkeypatch)
