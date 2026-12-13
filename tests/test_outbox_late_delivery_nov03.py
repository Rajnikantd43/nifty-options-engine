"""3 Nov 2026: one SMTP send outlived its 10 s delivery deadline (13:35, low memory and a
slow network). The email WAS delivered and every later one too, but the latched
DELIVERY_DEADLINE_UNKNOWN made the session UNRESOLVED (OUTBOX_FAULTED), so the day was
quarantined from learning. A late send that is recorded DELIVERED, followed by another
successful send, with no other fault anywhere in the outbox, is now recorded as
recovered. Every other case (lost or failed send, any other fault code, no later
success) still fails the session."""
import time

from app.alerts.base import DeliveryResult
from app.utils.deadline_lane import DeadlineLane
from tests.hardkill_child import build
from tests.test_oct21_incident_safety import eventually
from tests.test_storage_reliability_oct24 import _marker, ready

DEADLINE = .3          # stands in for the 10 s SMTP deadline


def _short_deadline(outbox):
    original = outbox.delivery.call_if_idle
    outbox.delivery.call_if_idle = (lambda fn, timeout, default=None, background=False:
                                    original(fn, DEADLINE, default, background))


def _slow_first_send(outbox, seconds=.8, deliver=True):
    notifier = outbox.notifiers[0]
    original, calls = notifier.send, []

    def send(subject, body):
        calls.append(subject)
        if len(calls) == 1:
            time.sleep(seconds)
            if not deliver:
                return DeliveryResult("email", False, 1, "smtp timeout")
        return original(subject, body)
    notifier.send = send
    return calls


def _late_send(env, deliver=True):
    outbox = env.runner.alerts
    _short_deadline(outbox)
    _slow_first_send(outbox, deliver=deliver)
    outbox.notify("[SHADOW] NIFTY agent warning", "slow")        # queued: returns before SMTP
    eventually(lambda: outbox.fault == "DELIVERY_DEADLINE_UNKNOWN", timeout=5)
    eventually(outbox.delivery.idle, timeout=5)               # the late send has returned
    return outbox


def test_lane_keeps_every_fault_code():
    lane = DeadlineLane("t", 1)
    lane.fault = "IO_FAILED"
    lane.fault = "DEADLINE_EXCEEDED"
    assert lane.fault == "DEADLINE_EXCEEDED" and lane.fault_codes == {"IO_FAILED", "DEADLINE_EXCEEDED"}
    lane.close()


def test_late_send_delivered_then_later_send_closes_clean(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    outbox = _late_send(env)
    outbox.notify("[PAPER] NIFTY daily summary", "later send")
    eventually(lambda: outbox.delivery.recovered(), timeout=5)
    assert env.safety.close() is True
    marker = _marker(env)
    assert marker["state"] == "CLEAN", marker
    assert marker["recovered_faults"] == [{"lane": "outbox-delivery", "fault": "DELIVERY_DEADLINE_UNKNOWN",
                                           "fault_events": 1, "late_deliveries": 1}]
    assert marker["notifications"]["faulted"] is False


def test_late_send_without_a_later_success_stays_unresolved(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    _late_send(env)
    assert env.safety.close() is False
    marker = _marker(env)
    assert marker["state"] == "UNRESOLVED" and "OUTBOX_FAULTED" in marker["reasons"]
    assert "recovered_faults" not in marker


def test_late_send_that_failed_is_never_forgiven(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    outbox = _late_send(env, deliver=False)
    outbox.notify("[PAPER] NIFTY daily summary", "later send")
    eventually(lambda: outbox.delivery.recovered(), timeout=5)
    assert outbox.recovered_delivery_fault() is None
    assert env.safety.close() is False
    marker = _marker(env)
    # FAULTED, or NOT_DRAINED while its retry is still pending: never CLEAN.
    assert marker["state"] == "UNRESOLVED" and any(r.startswith("OUTBOX_") for r in marker["reasons"])
    assert "recovered_faults" not in marker


def test_an_earlier_different_fault_is_not_hidden_by_the_late_send(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    env.runner.alerts.fault = "ENTRY_NOTIFICATION_EXPIRED"        # earlier, overwritten by the next
    outbox = _late_send(env)
    outbox.notify("[PAPER] NIFTY daily summary", "later send")
    eventually(lambda: outbox.delivery.recovered(), timeout=5)
    assert env.safety.close() is False
    marker = _marker(env)
    assert marker["state"] == "UNRESOLVED" and "OUTBOX_FAULTED" in marker["reasons"]
    assert "recovered_faults" not in marker


def test_a_storage_lane_fault_is_not_hidden_by_the_late_send(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    outbox = _late_send(env)
    outbox.io.fault = "SLOW_IO"
    outbox.io.fault = ""                                            # cleared later, still in history
    outbox.notify("[PAPER] NIFTY daily summary", "later send")
    eventually(lambda: outbox.delivery.recovered(), timeout=5)
    assert outbox.recovered_delivery_fault() is None
    assert env.safety.close() is False
    assert _marker(env)["state"] == "UNRESOLVED"


def test_strict_policy_is_unchanged(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    outbox = _late_send(env)
    outbox.notify("[PAPER] NIFTY daily summary", "later send")
    eventually(lambda: outbox.delivery.recovered(), timeout=5)
    outbox.policy = "strict"
    assert outbox.recovered_delivery_fault() is None
    outbox.policy = "recoverable"
    env.safety.close()
