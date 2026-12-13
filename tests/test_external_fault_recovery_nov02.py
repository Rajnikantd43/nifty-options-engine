"""2 Nov 2026: one option-chain timeout made every session UNRESOLVED (EXTERNAL_FAULTED),
so the run manifest showed live_safety INCOMPLETE and the evidence jobs quarantined the
day. An external (market-data) fault followed by a successful fetch is now recorded as
recovered; an unrecovered one, and faults on every other lane, still fail the session."""
import time

from app.utils.deadline_lane import DeadlineLane
from tests.hardkill_child import build
from tests.test_oct21_incident_safety import eventually
from tests.test_storage_reliability_oct24 import _marker, ready


def _timeout(lane):
    assert lane.call(lambda: time.sleep(.3) or True, .05, critical=True) is None
    assert lane.fault == "DEADLINE_EXCEEDED"
    eventually(lane.idle, timeout=3)


def test_recovered_needs_a_success_after_the_latest_fault():
    lane = DeadlineLane("t", 1)
    assert not lane.recovered()                                  # never faulted
    _timeout(lane)
    assert not lane.recovered()
    assert lane.call_if_idle(lambda: "chain", 1) == "chain"
    assert lane.recovered() and lane.fault == "DEADLINE_EXCEEDED"  # fault stays latched
    _timeout(lane)
    assert not lane.recovered()                                  # a newer fault, no success yet
    lane.close()


def test_chain_timeout_then_successful_fetch_closes_clean(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    _timeout(env.safety.io)
    assert env.safety.io.call_if_idle(lambda: "chain", 1) == "chain"
    assert env.safety.close() is True                           # manifest: live_safety DRAINED
    marker = _marker(env)
    assert marker["state"] == "CLEAN", marker
    assert marker["recovered_faults"] == [{"lane": "external", "fault": "DEADLINE_EXCEEDED",
                                           "fault_events": 1}]


def test_chain_timeout_without_a_later_success_stays_unresolved(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    _timeout(env.safety.io)
    assert env.safety.close() is False
    marker = _marker(env)
    assert marker["state"] == "UNRESOLVED" and "EXTERNAL_FAULTED" in marker["reasons"]
    assert "recovered_faults" not in marker


def test_other_lanes_are_not_forgiven_by_a_later_success(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    reports = env.safety.reports
    _timeout(reports)
    assert reports.call_if_idle(lambda: True, 1) is True
    assert reports.recovered()
    assert env.safety.close() is False
    marker = _marker(env)
    assert marker["state"] == "UNRESOLVED" and "REPORTS_FAULTED" in marker["reasons"]
    assert "recovered_faults" not in marker
