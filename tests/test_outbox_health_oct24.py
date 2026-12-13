"""24 Oct: outbox storage-fault health (engine-rc-2026-10-23.9).
Synthetic fixtures only; no network, email or broker.

The rc-.8 defect was reproduced independently (no Codex reproduction was on disk):
an outbox storage write fails (the storage lane latches IO_FAILED), yet under the
recoverable policy the outbox reports healthy again after RECOVERY_SECONDS although
the notice was never stored, nothing reports overall operational health, the fault
is forgotten at restart and the watcher never alerts. Invariants OF1-OF10 and the
injections F1-F13 are in docs/OUTBOX_HEALTH_2026-10-24.md.
"""
from datetime import datetime
import json
from pathlib import Path
import threading
import time

import pytest

import app.alerts.outbox as outbox
from app.market_data.models import Tick
from app.reports.early_alerts import engine_health_check, outbox_fault_check
from app.utils.time_utils import IST
from tests.hardkill_child import build, sent_subjects
from tests.test_cross_day_exit_recovery_oct24 import close, exits_sent, ready
from tests.test_oct21_incident_safety import eventually
from tests.test_position_reconciliation_oct24 import reconciliation

DAY = 86400
LOST = "OPS: notice whose write fails"


class FailingWrites:
    """Make outbox atomic_json raise OSError for matching writes (`times` of them)."""

    def __init__(self, monkeypatch, match, times=1):
        self.real, self.match, self.times, self.failed = outbox.atomic_json, match, times, 0
        monkeypatch.setattr("app.alerts.outbox.atomic_json", self)

    def __call__(self, path, value, *args, **kwargs):
        if self.times and self.match(Path(path), value):
            self.times -= 1
            self.failed += 1
            raise OSError("injected outbox write failure")
        return self.real(path, value, *args, **kwargs)


def subject_is(subject):
    return lambda path, value: isinstance(value, dict) and value.get("subject") == subject


def stored(root, subject):
    """Is a record for `subject` on disk? A read that collides with an atomic replace
    (Windows PermissionError) is retried, never read as "not stored"."""
    for path in (Path(root) / "data" / "alert_outbox").glob("*.json"):
        for _ in range(50):
            try:
                if json.loads(path.read_text(encoding="utf-8")).get("subject") == subject:
                    return True
                break
            except PermissionError:
                time.sleep(.01)
            except FileNotFoundError:
                break
    return False


def episode(env):
    return env.runner.alerts.status()["storage_fault"]


def entry_blocks(env):
    return env.safety.entry_blocks(env.runner.engine.build_snapshot(env.inputs))


def runtime_status(env):
    """The runtime-status fields the watcher and dashboard read (same derivation)."""
    now = datetime(2026, 10, 26, 11, 0, tzinfo=IST)
    return {"timestamp": now.isoformat(), "running": True, "position_monitor": env.safety.status(),
            "paper_position_open": env.runner._paper_position_open(), "storage_healthy": True,
            "operational_health": env.runner.operational_health()}


def watcher(status, root=None):
    now = datetime(2026, 10, 26, 11, 0, tzinfo=IST)
    streak = {}
    engine_health_check(status, now, streak)
    alerts = engine_health_check(status, now, streak)
    if root is not None:
        alerts += outbox_fault_check(Path(root) / "data", now)
    return alerts


def dashboard_outbox_state(status):
    import scripts.agent_dashboard as dash
    from app.config.settings import load_settings
    session = {"state": "ONLINE", "position_monitor": status["position_monitor"],
               "operational_health": status["operational_health"]}
    graph = dash.lineage(load_settings(), {"session": session, "agents": []},
                         {"collector": {"state": "CLOSED"}, "sources": []})
    return {n["id"]: n for n in graph["trading"]["nodes"]}["alert_outbox"]["state"]


@pytest.fixture
def fast_recovery(monkeypatch):
    monkeypatch.setattr("app.engine.live_safety.RECOVERY_SECONDS", .3)


# ----------------------------------------------------------- F1 reproduction
def test_failed_notice_write_is_never_reported_healthy_until_stored(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        inject = FailingWrites(monkeypatch, subject_is(LOST))
        alerts.notify(LOST, "an ordinary ops notice")
        eventually(lambda: inject.failed == 1)
        alerts.notify("OPS: later notice", "delivered after the failure")
        eventually(lambda: "OPS: later notice" in sent_subjects(tmp_path), timeout=5)

        # rc-.8: healthy() is True again after RECOVERY_SECONDS while LOST was never stored.
        def healthy_only_once_stored():
            if not alerts.healthy():
                return False
            assert stored(tmp_path, LOST), "outbox reported HEALTHY while the failed notice is not stored"
            return True
        eventually(healthy_only_once_stored, timeout=8)
        eventually(lambda: LOST in sent_subjects(tmp_path), timeout=5)
        assert sent_subjects(tmp_path).count(LOST) == 1
        fault = episode(env)
        assert fault["state"] == "RESOLVED" and fault["resolution"] == "PROBE_VERIFIED"
        assert "outbox-storage:IO_FAILED" in fault["causes"] and fault["lost"] == []
        on_disk = json.loads((alerts.root / "storage_fault.state").read_text(encoding="utf-8"))
        assert on_disk["id"] == fault["id"] and on_disk["state"] == "RESOLVED"
    finally:
        close(env, monkeypatch)


# --------------------------------------- F9/F10 propagation while OPEN
def test_open_fault_propagates_everywhere_and_keeps_entries_blocked(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        assert entry_blocks(env) == [] and env.runner.operational_health()["healthy"] is True
        inject = FailingWrites(monkeypatch, subject_is(LOST), times=10 ** 6)     # every retry fails
        alerts.notify(LOST, "body")
        eventually(lambda: inject.failed >= 1)
        alerts.notify("OPS: later notice", "delivered after the failure")
        eventually(lambda: "OPS: later notice" in sent_subjects(tmp_path), timeout=5)
        time.sleep(1.0)                               # well past RECOVERY_SECONDS, deliveries succeed
        assert alerts.healthy() is False and episode(env)["state"] == "OPEN"
        blocks = entry_blocks(env)
        assert "CRITICAL_IO_UNHEALTHY" in blocks and "OUTBOX_STORAGE_FAULT_UNRESOLVED" in blocks
        assert env.safety.io_block["outbox"] == "OUTBOX_STORAGE_FAULT"
        status = runtime_status(env)
        # The risk monitor's own health is separate (OF3): flat, monitored, healthy.
        assert status["position_monitor"]["healthy"] is True and status["position_monitor"]["monitoring"] == "FLAT"
        health = status["operational_health"]
        assert health["healthy"] is False and health["unhealthy"] == ["outbox"]
        sub = health["subsystems"]["outbox"]
        assert sub["state"] == "FAULTED" and sub["episode"] == episode(env)["id"]
        assert sub["cause"] == "OUTBOX_STORAGE_FAULT"
        assert health["subsystems"]["position_risk"]["healthy"] is True
        # Watcher: from runtime status and, independently, from the durable fault file.
        keys = [a["key"] for a in watcher(status, tmp_path)]
        assert "ops:outbox_unhealthy" in keys and f"ops:outbox_storage_fault:{sub['episode']}" in keys
        assert dashboard_outbox_state(status) == sub["state"] == "FAULTED"
        assert episode(env)["unpersisted"] and episode(env)["lost"] == []
        # Storage works again: the retained notice is stored, the probe passes, resolved.
        inject.times = 0
        eventually(alerts.healthy, timeout=8)
        assert LOST in [s for s in sent_subjects(tmp_path)] or stored(tmp_path, LOST)
        eventually(lambda: LOST in sent_subjects(tmp_path), timeout=5)
        status = runtime_status(env)
        assert status["operational_health"]["healthy"] is True and dashboard_outbox_state(status) == "HEALTHY"
        assert [a for a in watcher(status, tmp_path) if a["key"].startswith("ops:outbox")] == []
        assert entry_blocks(env) == []
    finally:
        close(env, monkeypatch)


# ------------------------------------------------ F2 cap refusal, F3 dropped job
def test_cap_refusal_and_dropped_job_record_lost_notices_never_resent(tmp_path, monkeypatch, fast_recovery):
    """A notice refused at admission (record cap, full queue) keeps the existing
    contract (reported, never queued or sent later); rc-.9 records it as LOST, so the
    outbox stays unhealthy until the owner acknowledges that exact episode."""
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        alerts.capacity = 0                                     # every ordinary record refused
        alerts.notify("OPS: refused by cap", "body")
        eventually(lambda: episode(env) is not None and episode(env)["state"] == "OPEN")
        assert "OUTBOX_SATURATED" in episode(env)["causes"]
        alerts.capacity = 128
        alerts.notify("OPS: after the cap", "body")
        eventually(lambda: "OPS: after the cap" in sent_subjects(tmp_path), timeout=5)
        first = episode(env)["id"]
        # F3: the storage queue is full; an ordinary write is dropped.
        gate = threading.Event()
        limit = alerts.io.capacity - alerts.io.reserve
        alerts.io.call(lambda: gate.wait(5), .001, False, critical=True)      # occupies the worker
        eventually(lambda: alerts.io.active_since is not None)
        while alerts.io.queue.qsize() < limit:                                 # then fill the queue
            alerts.io.call(lambda: gate.wait(5), .001, False, critical=True)
        alerts.notify("OPS: dropped", "body")
        assert alerts.io.dropped >= 1
        assert episode(env)["state"] == "OPEN" and episode(env)["id"] == first
        assert "QUEUE_SATURATED_NOTICE_REFUSED" in episode(env)["causes"]
        gate.set()
        time.sleep(1.0)                                         # lanes recover; nothing is resent
        assert [i["subject"] for i in episode(env)["lost"]] == ["OPS: refused by cap", "OPS: dropped"]
        assert episode(env)["state"] == "OPEN" and alerts.healthy() is False
        assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" in entry_blocks(env)
        sent = sent_subjects(tmp_path)
        assert "OPS: refused by cap" not in sent and "OPS: dropped" not in sent
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------ F4 corrupt record
def test_corrupt_record_keeps_fault_open_but_other_notices_still_deliver(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        bad = alerts.root / "corrupt.json"
        bad.write_text("{not json", encoding="utf-8")
        eventually(lambda: episode(env) is not None and episode(env)["state"] == "OPEN")
        assert "UNREADABLE_RECORD" in episode(env)["causes"]
        alerts.notify("OPS: still delivered", "body")
        eventually(lambda: "OPS: still delivered" in sent_subjects(tmp_path), timeout=5)
        time.sleep(.8)
        assert alerts.healthy() is False and episode(env)["state"] == "OPEN"
        bad.unlink()
        eventually(alerts.healthy, timeout=8)
        assert episode(env)["state"] == "RESOLVED"
    finally:
        close(env, monkeypatch)


# --------------------------------------------- F5 compare-and-set mismatch
def test_compare_and_set_mismatch_is_not_a_storage_fault(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        alerts.notify("OPS: delivered", "body")
        eventually(lambda: "OPS: delivered" in sent_subjects(tmp_path), timeout=5)
        (path,) = [p for p in alerts.root.glob("*.json")
                   if json.loads(p.read_text(encoding="utf-8")).get("subject") == "OPS: delivered"]
        eventually(lambda: json.loads(path.read_text(encoding="utf-8"))["state"] == "DELIVERED", timeout=5)
        assert alerts.io.call(lambda: alerts._transition(path, ("PENDING",), {"state": "X"}), 1,
                              critical=True) is None
        assert alerts.io.call(lambda: alerts._transition(alerts.root / "gone.json", ("PENDING",), {}), 1,
                              critical=True) is None
        assert alerts.io.fault == "" and episode(env) is None and alerts.healthy() is True
    finally:
        close(env, monkeypatch)


# ------------------------------------------------- F6 restart, nothing lost
def test_carried_over_fault_with_nothing_lost_blocks_until_probe_at_next_start(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)                     # RECOVERY_SECONDS 60: stays OPEN
    try:
        ready(env)
        inject = FailingWrites(monkeypatch, subject_is(LOST))
        env.runner.alerts.notify(LOST, "body")
        eventually(lambda: inject.failed == 1)
        eventually(lambda: LOST in sent_subjects(tmp_path), timeout=5)        # retried and delivered
        fault = episode(env)
        assert fault["state"] == "OPEN" and fault["unpersisted"] == [] and fault["lost"] == []
    finally:
        close(env, monkeypatch)
        monkeypatch.undo()
    monkeypatch.setattr("app.engine.live_safety.RECOVERY_SECONDS", .5)
    env = build(tmp_path, 1 + DAY, monkeypatch)
    try:
        carried = episode(env)
        assert carried["id"] == fault["id"] and carried["state"] == "OPEN" and carried["carried_over"]
        assert env.runner.alerts.healthy() is False
        assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" in entry_blocks(env)
        eventually(lambda: episode(env)["state"] == "RESOLVED", timeout=8)
        assert episode(env)["resolution"] == "PROBE_VERIFIED"
        assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" not in entry_blocks(env)
        assert sent_subjects(tmp_path).count(LOST) == 1                       # never resent
    finally:
        close(env, monkeypatch)


# --------------------------------- F6 restart with a lost notice: owner only
def test_lost_notice_needs_exact_owner_acknowledgement_across_restarts(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        inject = FailingWrites(monkeypatch, subject_is(LOST), times=10 ** 6)
        env.runner.alerts.notify(LOST, "body")
        eventually(lambda: inject.failed >= 1)
        fault_id = episode(env)["id"]
    finally:
        close(env, monkeypatch)
        monkeypatch.undo()
    acks = [None, {"outbox_storage_faults_acknowledged": ["osf-0000000000000000"]},
            {"outbox_storage_faults_acknowledged": "all"},
            {"outbox_storage_faults_acknowledged": [fault_id]}]
    for n, ack in enumerate(acks):
        monkeypatch.setattr("app.engine.live_safety.RECOVERY_SECONDS", .3)
        if ack is not None:
            reconciliation(tmp_path, ack)
        env = build(tmp_path, 1 + (n + 1) * DAY, monkeypatch)
        try:
            ready(env)
            if n < 3:
                time.sleep(1.0)
                fault = episode(env)
                assert fault["id"] == fault_id and fault["state"] == "OPEN", ack
                assert [item["subject"] for item in fault["lost"]] == [LOST]
                assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" in entry_blocks(env)
                if n == 2:
                    assert env.safety.status()["invalid_reconciliation"].get(
                        "outbox_storage_faults_acknowledged") == "MALFORMED"
            else:
                eventually(lambda: episode(env)["state"] == "RESOLVED", timeout=8)
                assert episode(env)["resolution"] == "OWNER_ACKNOWLEDGED"
                assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" not in entry_blocks(env)
            assert LOST not in sent_subjects(tmp_path)                        # nothing fabricated or resent
        finally:
            close(env, monkeypatch)
            monkeypatch.undo()


# ------------------------------------------------- F7 unreadable state file
def test_unreadable_fault_state_fails_closed(tmp_path, monkeypatch, fast_recovery):
    root = tmp_path / "data" / "alert_outbox"
    root.mkdir(parents=True)
    (root / "storage_fault.state").write_text("{truncated", encoding="utf-8")
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        time.sleep(.8)
        fault = episode(env)
        assert fault["state"] == "OPEN" and fault["first_cause"] == "FAULT_STATE_UNREADABLE"
        assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" in entry_blocks(env)
        fault_id = fault["id"]
    finally:
        close(env, monkeypatch)
        monkeypatch.undo()
    assert fault_id.startswith("osf-unreadable-")
    reconciliation(tmp_path, {"outbox_storage_faults_acknowledged": [fault_id]})
    monkeypatch.setattr("app.engine.live_safety.RECOVERY_SECONDS", .3)
    env = build(tmp_path, 1 + DAY, monkeypatch)
    try:
        # The unreadable file is replaced by the durable record of this same episode.
        eventually(lambda: episode(env)["state"] == "RESOLVED", timeout=8)
        assert episode(env)["id"] == fault_id
    finally:
        close(env, monkeypatch)


# -------------------------------------- F8 the fault record itself cannot be written
def test_fault_survives_restart_through_the_marker_when_its_file_cannot_be_written(tmp_path, monkeypatch,
                                                                                   fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        inject = FailingWrites(monkeypatch, lambda path, value: path.name == "storage_fault.state"
                               or subject_is(LOST)(path, value), times=10 ** 6)
        env.runner.alerts.notify(LOST, "body")
        eventually(lambda: inject.failed >= 2)
        fault_id = episode(env)["id"]
        assert env.runner.alerts.status()["storage_fault_recorded"] is False
        assert env.runner.alerts.healthy() is False
    finally:
        close(env, monkeypatch)
        monkeypatch.undo()
    assert not (tmp_path / "data" / "alert_outbox" / "storage_fault.state").exists()
    marker = json.loads((tmp_path / "data" / "safety_session.json").read_text(encoding="utf-8"))
    assert marker["outbox_storage_fault"]["id"] == fault_id
    assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" in marker["reasons"]
    monkeypatch.setattr("app.engine.live_safety.RECOVERY_SECONDS", .3)
    env = build(tmp_path, 1 + DAY, monkeypatch)
    try:
        ready(env)
        time.sleep(.8)
        assert episode(env)["id"] == fault_id and episode(env)["state"] == "OPEN"
        assert "OUTBOX_STORAGE_FAULT_UNRESOLVED" in entry_blocks(env)
        eventually(lambda: (tmp_path / "data" / "alert_outbox" / "storage_fault.state").exists())
    finally:
        close(env, monkeypatch)


def test_resolution_is_not_healthy_until_its_own_record_write_completes(tmp_path, monkeypatch, fast_recovery):
    """OF5: a RESOLVED episode whose record write is still in flight is not healthy."""
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        inject = FailingWrites(monkeypatch, subject_is(LOST))
        gate, writing = threading.Event(), threading.Event()

        def held(path, value, *args, **kwargs):
            if path.name == "storage_fault.state" and value.get("state") == "RESOLVED":
                writing.set()
                gate.wait(10)                                  # the RESOLVED write is in flight
            return inject(path, value, *args, **kwargs)
        monkeypatch.setattr("app.alerts.outbox.atomic_json", held)
        alerts.notify(LOST, "body")
        eventually(lambda: inject.failed == 1)
        eventually(writing.is_set, timeout=8)
        assert episode(env)["state"] == "RESOLVED"
        time.sleep(.3)
        assert alerts.healthy() is False and alerts.status()["storage_fault_recorded"] is False
        gate.set()
        eventually(alerts.healthy, timeout=5)
        on_disk = json.loads((alerts.root / "storage_fault.state").read_text(encoding="utf-8"))
        assert on_disk["state"] == "RESOLVED"
    finally:
        gate.set()
        close(env, monkeypatch)


# --------------------------------------------- F11 exit notice during an episode
def test_exit_notice_is_still_stored_and_sent_once_during_an_episode(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        assert env.runner.engine.run_cycle(env.inputs).alert_sent           # paper entry before the fault
        position = env.runner.engine.position
        eventually(lambda: not env.runner.journal.unresolved())
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        FailingWrites(monkeypatch, subject_is(LOST), times=10 ** 6)
        env.runner.alerts.notify(LOST, "body")
        eventually(lambda: episode(env) is not None and episode(env)["state"] == "OPEN")
        env.runner.state.on_tick(Tick(env.runner.settings.instruments.underlying_key, env.now[0],
                                      position.plan.stop - 10))
        env.runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))
        eventually(lambda: len(exits_sent(tmp_path)) == 1, timeout=8)
        time.sleep(.5)
        assert len(exits_sent(tmp_path)) == 1 and episode(env)["state"] == "OPEN"
    finally:
        close(env, monkeypatch)


# ------------------------------------- F12 delivered-record write fails after SMTP
def test_unwritten_delivery_outcome_opens_an_episode_and_is_rewritten(tmp_path, monkeypatch, fast_recovery):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        subject = "OPS: outcome write fails"
        inject = FailingWrites(monkeypatch, lambda path, value: isinstance(value, dict)
                               and value.get("subject") == subject and value.get("state") == "DELIVERED")
        alerts.notify(subject, "body")
        eventually(lambda: inject.failed == 1, timeout=5)
        assert episode(env)["state"] == "OPEN" and "RECORD_OUTCOME_UNWRITTEN" in episode(env)["causes"]
        eventually(alerts.healthy, timeout=8)
        (path,) = [p for p in alerts.root.glob("*.json")
                   if json.loads(p.read_text(encoding="utf-8")).get("subject") == subject]
        assert json.loads(path.read_text(encoding="utf-8"))["state"] == "DELIVERED"
        assert sent_subjects(tmp_path).count(subject) == 1
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------ F13 normal session
def test_normal_session_has_no_episode_and_is_operationally_healthy(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        env.runner.alerts.notify("OPS: normal", "body")
        eventually(lambda: "OPS: normal" in sent_subjects(tmp_path), timeout=5)
        status = runtime_status(env)
        assert episode(env) is None and status["operational_health"]["healthy"] is True
        assert dashboard_outbox_state(status) == "HEALTHY"
        assert [a for a in watcher(status, tmp_path) if a["key"].startswith("ops:outbox")] == []
        assert entry_blocks(env) == []
    finally:
        close(env, monkeypatch)
