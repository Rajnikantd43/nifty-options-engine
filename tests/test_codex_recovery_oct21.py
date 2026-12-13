"""Recovery of Codex's interrupted 21 Oct reliability session (Claude, 21 Oct evening).

Each test pins one repair in docs/CODEX_INTERRUPTED_SESSION_RECOVERY.md (R1-R4):
a latched fault keeps ENTRIES closed (Codex's design, unchanged) but no longer
silently drops journal data, kills later alert delivery or data fetches, or
blocks every later morning start. Synthetic fixtures only; no network, no email.
"""
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.alerts.base import DeliveryResult
from app.alerts.outbox import OutboxAlerts, _read   # _read retries the Windows replace lock
from app.engine.live_safety import LiveSafety
from app.storage.bounded_journal import BoundedJournal
from app.utils.deadline_lane import DeadlineLane
from tests.test_engine import make_engine
from tests.test_oct21_incident_safety import eventually, live_runner


def stuck(lane, gate):
    """Occupy the lane's worker with a job that outlives its deadline."""
    assert lane.call(lambda: gate.wait(120), .02, False) is False
    assert lane.fault == "DEADLINE_EXCEEDED"


# ------------------------------------------------------------------ R1 journal
def test_writes_after_a_deadline_fault_are_queued_in_order_not_dropped(tmp_path):
    _, _, journal = make_engine(tmp_path)
    bounded = BoundedJournal(journal)
    gate = threading.Event()
    try:
        stuck(bounded.lane, gate)
        for i in range(3):                                   # e.g. three cycles of decision inputs
            assert bounded.store.append_one("decision_inputs.csv", (f"2026-10-21T10:{i:02d}:00+05:30", "{}")) is False
        assert bounded.lane.queue.qsize() == 3 and bounded.lane.dropped == 0
        assert not bounded.healthy                            # entries still closed
    finally:
        gate.set()
    eventually(bounded.lane.idle)
    rows = journal.store.read("decision_inputs.csv")
    assert [r["timestamp"][14:16] for r in rows] == ["00", "01", "02"]   # all written, in order
    assert bounded.lane.fault == "DEADLINE_EXCEEDED"          # latched for the run
    bounded.close(5)


def test_reads_and_paths_bypass_the_lane_while_it_is_stuck(tmp_path):
    """The frozen S3 tracker calls store.path(); a False path would crash its cycle."""
    _, _, journal = make_engine(tmp_path)
    journal.store.append_one("decision_inputs.csv", ("t", "{}"))
    bounded = BoundedJournal(journal)
    gate = threading.Event()
    try:
        stuck(bounded.lane, gate)
        started = time.monotonic()
        assert isinstance(bounded.store.path("s3_forward.csv"), Path)
        assert len(bounded.store.read("decision_inputs.csv")) == 1
        assert bounded.store.root == journal.store.root
        assert time.monotonic() - started < .5
        assert bounded.store.writable() is False              # an I/O probe still fails closed
    finally:
        gate.set()
        bounded.close(5)


def test_queue_saturation_is_counted_and_observable():
    lane = DeadlineLane("t", capacity=1)
    gate = threading.Event()
    try:
        stuck(lane, gate)
        lane.call(lambda: True, .01, False, critical=True)    # queued
        assert lane.call(lambda: True, .01, False, critical=True) is False
        status = lane.status()
        assert status["fault"] == "QUEUE_SATURATED" and status["dropped"] == 1 and not status["healthy"]
    finally:
        gate.set()
        lane.close(1)


# ------------------------------------------------------------------ R3 fetches
def test_call_if_idle_resumes_work_but_keeps_the_fault_latched():
    lane = DeadlineLane("io", capacity=1)
    gate = threading.Event()
    calls = []
    try:
        stuck(lane, gate)
        assert lane.call_if_idle(lambda: calls.append(1) or "chain", 1, None) is None   # still stuck: not queued
        assert lane.queue.qsize() == 0 and calls == []
        gate.set()
        eventually(lane.idle)
        assert lane.call_if_idle(lambda: calls.append(1) or "chain", 1, None) == "chain"
        assert lane.fault == "DEADLINE_EXCEEDED"              # entry gate still sees the fault
    finally:
        gate.set()
        lane.close(1)


# ------------------------------------------------------------------ R2 outbox
def notifier(send):
    n = Mock()
    n.name, n.last_error = "email", ""
    n.configured.return_value = n.healthy.return_value = True
    n.send.side_effect = send
    return n


def test_late_smtp_result_is_recorded_and_later_alerts_still_deliver(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    gate, sent = threading.Event(), []
    def send(subject, body):
        if not sent:
            gate.wait(120)                                    # first SMTP send outlives 10 s... (gated)
        sent.append(subject)
        return DeliveryResult("email", True, 1)
    engine.alerts.notifiers = [notifier(send)]
    outbox = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    outbox.delivery.call = (lambda orig: (lambda fn, timeout, default=None, critical=False:
                                          orig(fn, .05, default, critical)))(outbox.delivery.call)
    try:
        assert outbox.notify("OPS first", "slow")
        eventually(lambda: outbox.fault == "DELIVERY_DEADLINE_UNKNOWN")
        assert outbox.notify("EXIT CALL second", "must not be lost")
        time.sleep(.3)
        assert sent == []                                      # first still stuck; second waits, not dropped
        gate.set()
        eventually(lambda: sent == ["OPS first", "EXIT CALL second"], timeout=5)
        eventually(lambda: sorted(_read(p)["state"]
                                  for p in (tmp_path / "outbox").glob("*.json")) == ["DELIVERED", "DELIVERED"])
        assert not outbox.healthy()                            # the fault stays latched: entries closed
    finally:
        gate.set()
        outbox.close()


def test_previous_day_records_are_archived_and_do_not_fault_today(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    root = tmp_path / "outbox"
    root.mkdir()
    yesterday = (datetime.now() - timedelta(days=1)).timestamp()
    for key, state in (("a", "DELIVERED"), ("b", "SENDING"), ("c", "PENDING")):
        (root / f"{key}.json").write_text(json.dumps({"id": key, "subject": "OPS", "body": "",
                                                       "state": state, "created_at": yesterday}))
    sender = notifier(lambda *_: DeliveryResult("email", True, 1))
    engine.alerts.notifiers = [sender]
    outbox = OutboxAlerts(engine.alerts, root)
    try:
        time.sleep(.4)
        assert outbox.carried_over == 2 and outbox.fault == ""
        assert not list(root.glob("*.json"))
        day = datetime.fromtimestamp(yesterday).date().isoformat()
        assert (root / "archive" / day / "a.json").exists()
        assert {p.name for p in (root / "unresolved" / day).iterdir()} == {"b.json", "c.json"}
        assert len((root / "unresolved.jsonl").read_text().splitlines()) == 2
        sender.send.assert_not_called()                        # never resent
    finally:
        outbox.close()


# ------------------------------------------------------------------ R4 next start
def test_previous_day_unclean_marker_no_longer_blocks_the_next_morning(tmp_path, monkeypatch):
    runner, now, _ = live_runner(tmp_path, monkeypatch)
    marker = runner.settings.storage.data_path() / "safety_session.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"state": "ARMED",
                                  "started_at": (now[0] - timedelta(days=1)).isoformat()}))
    safety = LiveSafety(runner, interval=.05)
    try:
        assert safety.prior_session["state"] == "ARMED"
        assert (marker.parent / safety.prior_session["archived_as"]).exists()
        assert json.loads(marker.read_text())["state"] == "ARMED"     # today's session armed
        events = runner.journal.target.store.read("system_events.csv") if hasattr(runner.journal, "target") \
            else runner.journal.store.read("system_events.csv")
        assert any("previous session not clean" in json.dumps(e) for e in events)
    finally:
        safety.close()
