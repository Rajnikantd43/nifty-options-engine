"""23 Oct storage fix: a slow OneDrive read in the outbox's background sweep must not
close entries; a genuinely stuck lane must still be reported. Synthetic fixtures."""
import threading
import time

import app.utils.deadline_lane as lane_module
from app.utils.deadline_lane import DeadlineLane
from tests.hardkill_child import build
from tests.test_oct21_incident_safety import eventually


def test_background_deadline_miss_is_counted_not_latched():
    lane = DeadlineLane("bg", capacity=16)
    gate = threading.Event()
    try:
        assert lane.call(lambda: gate.wait(1), .02, [], critical=True, background=True) == []
        assert lane.fault == "" and lane.background_misses == 1
        gate.set()
        eventually(lane.idle)
        assert lane.current_fault(60) == ""
        # A normal (non-background) miss still latches, as before.
        gate.clear()
        assert lane.call(lambda: gate.wait(1), .02, False, critical=True) is False
        assert lane.fault == "DEADLINE_EXCEEDED"
    finally:
        gate.set()
        lane.close(1)


def test_busy_is_not_faulty_but_stuck_is(monkeypatch):
    monkeypatch.setattr(lane_module, "STUCK_SECONDS", .3)
    lane = DeadlineLane("busy", capacity=16)
    gate = threading.Event()
    try:
        lane.fault = "DEADLINE_EXCEEDED"
        assert lane.call(lambda: True, 1, False, critical=True) is True
        time.sleep(.05)
        lane.call(lambda: gate.wait(5), .01, None, critical=True, background=True)   # running, short
        assert not lane.idle()
        assert lane.current_fault(0.0) == ""                      # busy is not faulty (old code: faulty)
        time.sleep(.4)
        assert lane.current_fault(0.0) == "DEADLINE_EXCEEDED"     # stuck keeps the fault
        lane.fault = ""
        assert lane.current_fault(0.0) == "LANE_STUCK"            # stuck without a latched fault
        assert lane.current_fault(None) == ""                     # strict view unchanged
    finally:
        gate.set()
        lane.close(1)


def test_slow_outbox_sweep_does_not_close_entries(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        eventually(lambda: env.safety.status()["monitoring"] == "FLAT")
        alerts = env.runner.alerts
        original = alerts._scan
        slow = {"n": 3}
        def scan():
            if slow["n"]:
                slow["n"] -= 1
                time.sleep(.35)                                   # past the 0.2 s sweep deadline
            return original()
        alerts._scan = scan
        eventually(lambda: slow["n"] == 0, timeout=5)
        eventually(alerts.io.idle)
        assert alerts.io.fault == "" and alerts.io.background_misses >= 1
        assert alerts.healthy()
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "CRITICAL_IO_UNHEALTHY" not in env.safety.entry_blocks(snapshot)
        result = env.runner.engine.run_cycle(env.inputs)          # a valid entry still opens
        assert result.alert_sent, result.notes
    finally:
        env.safety.close()


def test_hung_outbox_disk_still_refuses_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(lane_module, "STUCK_SECONDS", .3)
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        eventually(lambda: env.safety.status()["monitoring"] == "FLAT")
        alerts = env.runner.alerts
        original = alerts._scan
        alerts._scan = lambda: (gate.wait(10), original())[1]
        eventually(lambda: alerts.io.stuck(), timeout=3)
        assert not alerts.healthy()
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "CRITICAL_IO_UNHEALTHY" in env.safety.entry_blocks(snapshot)
        result = env.runner.engine.run_cycle(env.inputs)
        assert env.runner.engine.position is None, result.notes
    finally:
        gate.set()
        env.safety.close()
