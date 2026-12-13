"""Independent release-copy probes; no production writes or network."""
import json
import threading
import time

from tests.hardkill_child import build, sent_subjects
from tests.test_oct21_incident_safety import eventually


def test_slow_sending_persistence_still_delivers_committed_entry(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        eventually(lambda: env.safety.status()["monitoring"] == "FLAT")
        alerts = env.runner.alerts
        transition = alerts._transition

        def slow_transition(path, expected, changes):
            if changes.get("state") == "SENDING":
                time.sleep(.35)  # normal reported storage tail, below SLOW_IO
            return transition(path, expected, changes)

        monkeypatch.setattr(alerts, "_transition", slow_transition)
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent and env.runner.engine.position.is_open
        eventually(lambda: not env.runner.journal.unresolved())
        time.sleep(2.5)
        records = [json.loads(p.read_text()) for p in alerts.root.glob("*.json")]
        evidence = {"sent": sent_subjects(tmp_path),
                    "states": [r["state"] for r in records],
                    "io_fault": alerts.io.current_fault(60),
                    "background_misses": alerts.io.background_misses,
                    "position_durable": not env.runner.journal.unresolved()}
        assert len(sent_subjects(tmp_path)) == 1, json.dumps(evidence)
    finally:
        # This test intentionally creates a stuck notification; avoid a 20s drain.
        monkeypatch.setattr("app.engine.live_safety.NOTIFY_DRAIN_SECONDS", .1)
        env.safety.close()


def test_slow_release_keeps_undelivered_entry_in_backlog(tmp_path, monkeypatch):
    monkeypatch.setattr("app.alerts.outbox.ENTRY_BACKLOG_SECONDS", .2)
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    entered = threading.Event()
    try:
        eventually(lambda: env.safety.status()["monitoring"] == "FLAT")
        alerts = env.runner.alerts
        transition = alerts._transition
        send = alerts.notifiers[0].send

        def slow_transition(path, expected, changes):
            if changes.get("state") == "PENDING" and "released_at" in changes:
                time.sleep(.35)
            return transition(path, expected, changes)

        def delayed_send(subject, body):
            entered.set()
            gate.wait(8)
            return send(subject, body)

        monkeypatch.setattr(alerts, "_transition", slow_transition)
        monkeypatch.setattr(alerts.notifiers[0], "send", delayed_send)
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent and env.runner.engine.position.is_open
        assert entered.wait(3)
        time.sleep(.3)
        assert alerts.entry_backlog(), json.dumps({"released": alerts.released,
            "holds": list(alerts.holds), "backlog": alerts.entry_backlog(),
            "misses": alerts.io.background_misses, "sent": sent_subjects(tmp_path)})
    finally:
        gate.set()
        monkeypatch.setattr("app.engine.live_safety.NOTIFY_DRAIN_SECONDS", .5)
        env.safety.close()
