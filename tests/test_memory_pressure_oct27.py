"""27 Oct 2026: the laptop ran out of RAM (90-97% load, ~21 GB committed on 8 GB by
other applications). Paging stalled the engine all session; the gap probe reported
the engine's own memory as 0 MB, and the SLOW_IO alerts said emails "may be lost"
when nothing was lost. Synthetic readers: no dependence on this machine's memory."""
from datetime import datetime, timedelta
import inspect
import sys

import pytest

from app.reports import early_alerts as ea
from app.utils import gap_probe
from app.utils.time_utils import IST

MONDAY = datetime(2026, 10, 26, 9, 0, tzinfo=IST)
APPS = [("Code", 18, 4341), ("chrome", 17, 2305), ("python", 1, 40)]


# ------------------------------------------------------------- probe readers
@pytest.mark.skipif(sys.platform != "win32", reason="Windows memory API")
def test_probe_reports_this_process_memory_not_zero():
    reading = gap_probe.memory()
    assert reading["working_set_mb"] > 0 and reading["page_faults"] > 0      # was always 0.0 / 0
    assert reading["available_mb"] > 0 and 0 < reading["memory_load_percent"] <= 100


@pytest.mark.skipif(sys.platform != "win32", reason="Windows memory API")
def test_top_processes_names_largest_applications_without_paths():
    ranked = gap_probe.top_processes(50)
    assert ranked and all(isinstance(n, str) and "\\" not in n and not n.lower().endswith(".exe") for n, _, _ in ranked)
    assert [mb for _, _, mb in ranked] == sorted((mb for _, _, mb in ranked), reverse=True)
    assert any(n.lower().startswith("python") and mb > 0 for n, _, mb in ranked)    # this test process


def test_readers_never_raise(monkeypatch):
    monkeypatch.setattr(gap_probe, "_windows_api", lambda: (_ for _ in ()).throw(OSError("no api")))
    assert gap_probe.memory() == {} and gap_probe.top_processes() == []


# ------------------------------------------------------------- watcher alert
def run(minutes, available, seen=None, start=MONDAY, holidays=()):
    seen = {} if seen is None else seen
    out = []
    for i in range(minutes * 3 + 1):                                  # watcher polls ~20 s apart
        out += ea.memory_check(start + timedelta(seconds=20 * i), seen, holidays,
                               read=lambda: {"available_mb": available}, top=lambda n: APPS)
    return out, seen


def test_low_memory_alerts_once_it_has_persisted_and_names_the_applications():
    out, _ = run(1, 800)
    assert out == []                                                 # under 2 minutes: transient
    out, _ = run(3, 800)
    keys = {a["key"] for a in out}
    assert keys == {"ops:memory_pressure:low"} and out[0]["kind"] == "OPS"
    body = out[0]["body"]
    assert "Free RAM 800 MB" in body and "Code 4.2 GB (18 processes)" in body and "python 0.0 GB" in body
    assert "Positions and their stops are unaffected" in body


def test_severe_memory_is_a_second_level_and_recovery_restarts_the_clock():
    out, seen = run(3, 300)
    assert {a["key"] for a in out} == {"ops:memory_pressure:low", "ops:memory_pressure:severe"}
    assert out[-1]["subject"].startswith("CRITICAL: VERY LOW MEMORY: 300 MB free")
    later = MONDAY + timedelta(minutes=10)
    assert ea.memory_check(later, seen, read=lambda: {"available_mb": 2500}, top=lambda n: APPS) == []
    assert seen == {}                                                # recovered
    out, _ = run(1, 300, seen, start=later + timedelta(seconds=20))
    assert out == []                                                 # new episode must persist again


def test_memory_check_window_weekend_holiday_and_missing_reading():
    assert run(3, 300, start=MONDAY.replace(hour=8, minute=0))[0] == []          # before 08:30
    assert run(3, 300, start=MONDAY.replace(hour=15, minute=31))[0] == []        # after 15:30
    assert run(3, 300, start=MONDAY + timedelta(days=5))[0] == []                 # Saturday
    assert run(3, 300, holidays=("2026-10-26",))[0] == []
    assert ea.memory_check(MONDAY, {}, read=lambda: {}, top=lambda n: APPS) == []


def test_watcher_runs_the_memory_check_every_poll():
    from scripts import early_alerts as watcher
    assert "ea.memory_check(now, state.setdefault(\"memory_seen\", {})" in inspect.getsource(watcher.main)


# ------------------------------------------------------------- alert wording
def status(outbox, storage_healthy=True, journal=None):
    return {"timestamp": MONDAY.replace(hour=10).isoformat(), "running": True,
            "position_monitor": {"healthy": True, "worker_alive": True}, "storage_healthy": storage_healthy,
            "operational_health": {"subsystems": {"outbox": outbox, "journal": journal or {}}}}


def health(snapshot):
    streak, now = {}, MONDAY.replace(hour=10)
    ea.engine_health_check(snapshot, now, streak)
    return {a["key"]: a for a in ea.engine_health_check(snapshot, now, streak)}


def test_slow_outbox_without_loss_says_delayed_not_lost():
    alert = health(status({"healthy": False, "state": "DEGRADED", "cause": "SLOW_IO", "episode": None,
                           "lost": 0, "unstored": 0}))["ops:outbox_unhealthy"]
    assert "delayed, not lost" in alert["body"] and "may be delayed or lost" not in alert["body"]
    assert "low free RAM" in alert["body"]


def test_outbox_episode_or_loss_keeps_the_critical_wording():
    for outbox in ({"healthy": False, "state": "FAULTED", "cause": "SLOW_IO", "episode": "f1", "lost": 0, "unstored": 1},
                   {"healthy": False, "state": "DEGRADED", "cause": "SLOW_IO", "episode": None, "lost": 2, "unstored": 0},
                   {"healthy": False, "state": "DEGRADED", "cause": "IO_FAILED", "episode": None, "lost": 0, "unstored": 0}):
        body = health(status(outbox))["ops:outbox_unhealthy"]["body"]
        assert "may be delayed or lost" in body and "delayed, not lost" not in body


def test_storage_alert_names_its_cause():
    alerts = health(status({"healthy": True}, storage_healthy=False,
                           journal={"healthy": True, "state": "HEALTHY", "cause": "", "lane_fault": "SLOW_IO"}))
    body = alerts["ops:storage_unhealthy"]["body"]
    assert body.startswith("Entries are blocked while storage is unhealthy.") and "Cause SLOW_IO." in body
    alerts = health(status({"healthy": True}, storage_healthy=False))
    assert alerts["ops:storage_unhealthy"]["body"] == "Entries are blocked while storage is unhealthy."
