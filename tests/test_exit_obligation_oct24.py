"""24 Oct: exit-notice obligations under a full notification queue (Codex review
of engine-rc-2026-10-23.2). Synthetic fixtures only; no network, email or broker.

Reproduction of the reported defect: the position is durably CLOSED, the outbox
storage queue is full, the exit notice intent was not persisted, and it was never
delivered after the queue recovered. Codex's original test file was not available
in this workspace; `test_full_queue_exit_is_persisted_and_delivered_after_recovery`
reproduces the reported evidence exactly (same fixture, same assertions on
durable CLOSE, persisted intent and eventual single delivery).
"""
import json
import threading
import time
import uuid

from app.alerts.outbox import _read, obligation_id
from app.market_data.models import Tick
from tests.hardkill_child import build, sent_subjects
from tests.test_oct21_incident_safety import eventually


def ready(env):
    eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED"), timeout=5)


def records(env):
    return [_read(p) for p in env.runner.alerts.root.glob("*.json")]


def close(env, monkeypatch, drain=.5):
    monkeypatch.setattr("app.engine.live_safety.NOTIFY_DRAIN_SECONDS", drain)
    env.safety.close()


def open_position(env):
    result = env.runner.engine.run_cycle(env.inputs)
    assert result.alert_sent and env.runner.engine.position.is_open
    eventually(lambda: not env.runner.journal.unresolved())
    return env.runner.engine.position


def breach_stop(env, position):
    env.runner.state.on_tick(Tick(env.runner.settings.instruments.underlying_key, env.now[0],
                                  position.plan.stop - 10))
    env.runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))


def fill_storage_queue(alerts, gate):
    """Saturate the outbox storage lane with ordinary jobs (as Codex did)."""
    for _ in range(alerts.io.capacity):
        alerts.io.call(lambda: gate.wait(20) or True, .001, None, critical=True, background=True)


def durable_closed(env, position_id):
    states = env.runner.journal.target.store.read("position_state.csv")
    return any(r["position_id"] == position_id and not json.loads(r["state_json"])["position"]["is_open"]
               for r in states)


def exit_subjects(tmp_path):
    return [s for s in sent_subjects(tmp_path) if "exit" in s.lower()]


# ------------------------------------------------------------- reproduction
def test_full_queue_exit_is_persisted_and_delivered_after_recovery(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        alerts = env.runner.alerts
        position = open_position(env)
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)        # entry notice
        fill_storage_queue(alerts, gate)
        breach_stop(env, position)
        eventually(lambda: env.runner.engine.position is None or not env.runner.engine.position.is_open)
        eventually(lambda: durable_closed(env, position.position_id), timeout=5)  # exit durable, not delayed
        key = obligation_id({"position_id": position.position_id, "is_open": False, "remaining_quantity": 0})
        gate.set()                                                                # queue capacity returns
        eventually(lambda: (alerts.root / f"{key}.json").exists(), timeout=10)  # intent persisted
        eventually(lambda: len(exit_subjects(tmp_path)) == 1, timeout=10)       # delivered once
        time.sleep(.5)
        assert len(exit_subjects(tmp_path)) == 1
        assert sent_subjects(tmp_path)[0].lower().find("exit") == -1             # entry before exit
        assert not alerts.obligations
    finally:
        gate.set()
        close(env, monkeypatch)


def test_exit_obligation_survives_overflow_and_record_cap(tmp_path, monkeypatch):
    """Every lane slot (reserved too) busy and the 128-record cap reached."""
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        alerts = env.runner.alerts
        position = open_position(env)
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        for _ in range(alerts.capacity):                                         # record cap
            key = uuid.uuid4().hex
            (alerts.root / f"{key}.json").write_text(json.dumps(
                {"id": key, "state": "HELD", "subject": "OPS filler", "body": "", "created_at": time.time()}))
        for _ in range(alerts.io.capacity):                                      # every slot
            alerts.io.call(lambda: gate.wait(20) or True, .001, None, critical=True, reserved=True,
                           background=True)
        breach_stop(env, position)
        eventually(lambda: durable_closed(env, position.position_id), timeout=5)
        assert not alerts.healthy()                                              # surfaced
        gate.set()
        eventually(lambda: len(exit_subjects(tmp_path)) == 1, timeout=10)
    finally:
        gate.set()
        close(env, monkeypatch)


def test_failed_obligation_write_is_surfaced_and_retried_once(tmp_path, monkeypatch):
    import app.alerts.outbox as outbox_module
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        position = open_position(env)
        eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
        real = outbox_module.atomic_json
        failures = {"left": 2}

        def flaky(path, doc):
            if str(doc.get("id", "")).startswith("exit-") and failures["left"]:
                failures["left"] -= 1
                raise OSError("disk")
            return real(path, doc)
        monkeypatch.setattr(outbox_module, "atomic_json", flaky)
        breach_stop(env, position)
        eventually(lambda: durable_closed(env, position.position_id), timeout=5)
        eventually(lambda: alerts.fault == "EXIT_NOTICE_UNPERSISTED", timeout=5)
        eventually(lambda: len(exit_subjects(tmp_path)) == 1, timeout=10)       # retried after recovery
        time.sleep(.5)
        assert len(exit_subjects(tmp_path)) == 1 and failures["left"] == 0 and not alerts.obligations
    finally:
        close(env, monkeypatch)


# -------------------------------------------------------- crash and restart
def test_restart_recreates_an_exit_notice_that_never_persisted_exactly_once(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    alerts = env.runner.alerts
    position = open_position(env)
    eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
    monkeypatch.setattr(alerts, "_persist_obligation", lambda key, doc: None)    # killed before the write
    breach_stop(env, position)
    eventually(lambda: durable_closed(env, position.position_id), timeout=5)
    close(env, monkeypatch, drain=.1)
    assert exit_subjects(tmp_path) == []
    env = build(tmp_path, 30, monkeypatch, restore=True)
    try:
        resolutions = [r for r in env.runner.alerts.restart_resolutions if r[2] == "EXIT_NOTICE_RECREATED"]
        assert len(resolutions) == 1
        eventually(lambda: len(exit_subjects(tmp_path)) == 1, timeout=10)
        assert "RECOVERED" in exit_subjects(tmp_path)[0]                       # honest label
    finally:
        close(env, monkeypatch)
    env = build(tmp_path, 60, monkeypatch, restore=True)                       # idempotent
    try:
        time.sleep(1)
        assert len(exit_subjects(tmp_path)) == 1
        assert not [r for r in env.runner.alerts.restart_resolutions if r[2] == "EXIT_NOTICE_RECREATED"]
    finally:
        close(env, monkeypatch)


def test_restart_never_recreates_or_resends_an_ambiguous_exit(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    alerts = env.runner.alerts
    position = open_position(env)
    eventually(lambda: len(sent_subjects(tmp_path)) == 1, timeout=5)
    gate = threading.Event()
    send = alerts.notifiers[0].send
    monkeypatch.setattr(alerts.notifiers[0], "send", lambda s, b: (gate.wait(30), send(s, b))[1])
    breach_stop(env, position)
    eventually(lambda: any(r.get("kind") == "EXIT" and "smtp_started_at" in r for r in records(env)), timeout=8)
    close(env, monkeypatch, drain=.1)                                          # SMTP outcome unknown
    env = build(tmp_path, 30, monkeypatch, restore=True)
    try:
        assert env.runner.alerts.fault == "AMBIGUOUS_DELIVERY_AFTER_RESTART"
        assert not [r for r in env.runner.alerts.restart_resolutions if r[2] == "EXIT_NOTICE_RECREATED"]
        time.sleep(1)
        assert exit_subjects(tmp_path) == []
        assert [r["state"] for r in records(env) if r.get("kind") == "EXIT"] == ["SENDING"]
    finally:
        gate.set()
        close(env, monkeypatch)


# ---------------------------------------------- repeated saturation, journals
def test_repeated_saturation_keeps_journals_and_notices_consistent(tmp_path, monkeypatch):
    """Three sessions; each saturates the queue at entry time (the entry is refused
    and leaves no journal row) and again at exit time (the exit is durable at once,
    its notice later). Risk limits are left untouched."""
    for session in range(3):
        root = tmp_path / f"s{session}"
        env = build(root, 1, monkeypatch)
        gate = threading.Event()
        try:
            ready(env)
            alerts = env.runner.alerts
            fill_storage_queue(alerts, gate)
            refused = env.runner.engine.run_cycle(env.inputs)
            assert not refused.alert_sent and env.runner.engine.position is None
            gate.set()
            eventually(alerts.io.idle, timeout=10)
            alerts.io.fault = ""
            alerts.fault = ""
            gate = threading.Event()
            position = open_position(env)
            eventually(lambda: len(sent_subjects(root)) == 1, timeout=10)
            fill_storage_queue(alerts, gate)
            started = time.monotonic()
            breach_stop(env, position)
            eventually(lambda: durable_closed(env, position.position_id), timeout=5)
            assert time.monotonic() - started < 3                          # the exit never waits on the queue
            gate.set()
            eventually(lambda: len(sent_subjects(root)) == 2, timeout=10)
            time.sleep(.3)
            store = env.runner.journal.target.store
            states = [json.loads(r["state_json"])["position"] for r in store.read("position_state.csv")]
            assert [x["position_id"] for x in states if x["is_open"]] and len({x["position_id"] for x in states}) == 1
            assert [r["status"] for r in store.read("paper_trades.csv")][-1] == "CLOSED"
            assert len(exit_subjects(root)) == 1 and "exit" not in sent_subjects(root)[0].lower()
            assert not env.runner.journal.unresolved() and not alerts.obligations
        finally:
            gate.set()
            close(env, monkeypatch)
