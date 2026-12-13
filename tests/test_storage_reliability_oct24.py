"""24 Oct storage and reliability remediation. Synthetic fixtures only; no network.

Reproduces the 23 Oct session's storage blocks (one slow write re-latched on
every later write; OneDrive-like latency closed entries), and checks that
genuinely unhealthy storage still fails closed, that shutdown drains the daily
summary after position finality without claiming delivery, that risk-worker gaps
record their evidence, and the local-runtime path, mirror and migration tools.
"""
import json
import random
import threading
import time
from pathlib import Path

import pytest

import app.utils.deadline_lane as lane_module
import app.engine.live_safety as safety_module
from app.config import runtime_paths
from app.storage.bounded_journal import BoundedJournal
from app.utils.deadline_lane import DeadlineLane
from tests.hardkill_child import build, sent_subjects
from tests.test_oct21_incident_safety import eventually

ROOT = Path(__file__).resolve().parents[1]


def ready(env):
    eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED"), timeout=5)


class SlowOnce:
    """Store stand-in: the first append takes `first` seconds, the rest are instant."""
    def __init__(self, first=.3):
        self.first, self.rows, self.recently_healthy = first, [], True

    def append_one(self, name, row):
        if self.first:
            delay, self.first = self.first, 0
            time.sleep(delay)
        self.rows.append((name, row))
        return True


class Target:
    healthy = True

    def __init__(self, store):
        self.store = store


# ------------------------------------------------------------ 23 Oct reproduction
def test_one_slow_write_relatched_on_every_later_write_before_the_fix():
    """Root cause of the 860 journal fault events: `healthy = healthy and saved`
    re-latched while an earlier fault was still inside its recovery window."""
    journal = BoundedJournal(Target(SlowOnce(.3)), recovery=None)    # 0.1 s deadline, latching
    try:
        journal.store.append_one("position_updates.csv", ("t", 1, 2))       # misses the deadline
        eventually(journal.lane.idle)
        for _ in range(20):                                               # old engine expression
            saved = journal.store.append_one("position_updates.csv", ("t", 1, 2))
            journal.healthy = journal.healthy and saved
        assert journal.lane.faults == 21                                  # 1 miss + 20 re-latches
    finally:
        journal.lane.close(1)


def test_fixed_engine_pattern_latches_only_real_failures():
    journal = BoundedJournal(Target(SlowOnce(.3)), recovery=.2)
    try:
        assert journal.store.append_one("position_updates.csv", ("t", 1, 2)) is True   # accepted, queued
        eventually(journal.lane.idle)
        for _ in range(20):
            saved = journal.store.append_one("position_updates.csv", ("t", 1, 2))
            if not saved:
                journal.healthy = False
        assert journal.lane.faults == 0 and journal.lane.background_misses == 1
        assert journal.healthy and len(journal.target.store.rows) == 21          # every row, in order
    finally:
        journal.lane.close(1)


def test_onedrive_like_latency_keeps_entries_open_and_rows_complete(tmp_path, monkeypatch):
    """Every journal write takes 0.12-0.45 s (the 23 Oct tail on OneDrive). Before
    the fix each miss closed entries (CRITICAL_IO_UNHEALTHY / data directory not
    writable). Now writes queue in order and entries stay open."""
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        store = env.runner.journal.target.store
        original = store.append
        rng = random.Random(23)

        def slow_append(name, rows):
            time.sleep(rng.uniform(.12, .45))
            return original(name, rows)
        monkeypatch.setattr(store, "append", slow_append)
        before = store.row_count("decision_inputs.csv")
        for _ in range(3):
            env.runner.journal.store.append_one("decision_inputs.csv", ("2026-10-23T10:20:00+05:30", "{}"))
        assert env.runner.journal.store.writable() is True              # slow probe is still writable
        lane = env.runner.journal.lane
        assert lane.fault == "" and lane.background_misses >= 1
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "CRITICAL_IO_UNHEALTHY" not in env.safety.entry_blocks(snapshot)
        eventually(lane.idle, timeout=10)
        assert store.row_count("decision_inputs.csv") == before + 3
    finally:
        env.safety.close()


# ----------------------------------------------------- genuine trouble still closes
def test_hung_journal_disk_closes_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(lane_module, "STUCK_SECONDS", .3)
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        store = env.runner.journal.target.store
        original = store.append
        monkeypatch.setattr(store, "append", lambda name, rows: (gate.wait(10), original(name, rows))[1])
        env.runner.journal.store.append_one("decision_inputs.csv", ("t", "{}"))
        eventually(env.runner.journal.lane.stuck, timeout=3)
        assert not env.runner.journal.healthy
        assert env.runner.journal.store.writable() is False               # stuck storage is not writable
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "CRITICAL_IO_UNHEALTHY" in env.safety.entry_blocks(snapshot)
        assert env.safety.status()["last_io_block"]["journal"] == "LANE_STUCK"    # attributed
    finally:
        gate.set()
        env.safety.close()


def test_failed_write_latches_and_slow_write_latches_slow_io(monkeypatch):
    monkeypatch.setattr(lane_module, "STUCK_SECONDS", .2)
    lane = DeadlineLane("t", capacity=8)
    try:
        assert lane.call(lambda: False, 1, None, critical=True, background=True) is False
        assert lane.fault == "IO_FAILED"                                  # a real failure still latches
        lane.fault = ""
        lane.call(lambda: time.sleep(.3) or True, .05, None, critical=True, background=True)
        eventually(lane.idle)
        assert lane.fault == "SLOW_IO" and lane.slow_jobs == 1
        assert lane.current_fault(60) == "SLOW_IO"                        # held for the recovery window
        assert lane.call(lambda: True, 1, None, critical=True) is True
        assert lane.current_fault(0.0) == ""                              # then recovers
    finally:
        lane.close(1)


def test_position_transitions_stay_acknowledged_by_sequence(tmp_path, monkeypatch):
    """Unchanged: an OPEN that is not yet durable keeps entries closed and the
    entry unreported, even though telemetry no longer latches."""
    env = build(tmp_path, 1, monkeypatch)
    gate = threading.Event()
    try:
        ready(env)
        journal = env.runner.journal
        original = journal.target.write_paper_trade
        journal.target.write_paper_trade = lambda p: (gate.wait(30), original(p))[1]
        result = env.runner.engine.run_cycle(env.inputs)
        assert not result.alert_sent and journal.unresolved()
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "POSITION_PERSISTENCE_UNCONFIRMED" in env.safety.entry_blocks(snapshot)
        gate.set()
        eventually(lambda: not journal.unresolved(), timeout=5)
    finally:
        gate.set()
        env.safety.close()


# ------------------------------------------------------------------- shutdown
def _marker(env):
    return json.loads((env.runner.settings.storage.data_path() / "safety_session.json").read_text())


def test_daily_summary_finishes_before_shutdown_after_position_finality(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    notifier = env.runner.alerts.notifiers[0]
    original = notifier.send
    notifier.send = lambda s, b: (time.sleep(1.5), original(s, b))[1]     # SMTP ~1.5 s
    seen = {}
    close = env.runner.alerts.close

    def spy(drain=0.0):
        seen["marker"] = _marker(env)                                     # written before the drain
        return close(drain=drain)
    env.runner.alerts.close = spy
    env.runner.alerts.notify("[PAPER] NIFTY daily summary", "text")
    env.safety.close()
    assert seen["marker"]["reasons"] == ["NOTIFICATIONS_DRAINING"]
    assert seen["marker"]["exposure_unresolved"] is False
    assert "[PAPER] NIFTY daily summary" in sent_subjects(tmp_path)
    final = _marker(env)
    assert final["state"] == "CLEAN", final
    states = [json.loads(p.read_text())["state"] for p in (tmp_path / "data" / "alert_outbox").glob("*.json")]
    assert "SENDING" not in states


def test_hung_smtp_at_shutdown_is_reported_never_claimed(tmp_path, monkeypatch):
    monkeypatch.setattr(safety_module, "NOTIFY_DRAIN_SECONDS", .5)
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    env.runner.alerts.notifiers[0].hang = True
    env.runner.alerts.notify("[PAPER] NIFTY daily summary", "text")
    eventually(lambda: env.runner.alerts.delivery.active_since is not None, timeout=3)
    env.safety.close()
    marker = _marker(env)
    assert marker["state"] == "UNRESOLVED" and "OUTBOX_NOT_DRAINED" in marker["reasons"]
    assert marker["notifications"]["send_in_progress"] is True
    assert marker["exposure_unresolved"] is False                         # does not block the next start


def test_historical_lane_fault_is_faulted_not_not_drained(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    ready(env)
    env.runner.journal.lane.fault = "DEADLINE_EXCEEDED"                 # earlier in the session
    env.safety.close()
    marker = _marker(env)
    assert "JOURNAL_FAULTED" in marker["reasons"] and "JOURNAL_NOT_DRAINED" not in marker["reasons"]
    assert marker["state"] == "UNRESOLVED" and marker["exposure_unresolved"] is False


# ---------------------------------------------------------------- gap evidence
def test_gap_evidence_identifies_position_lock_contention(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        ready(env)
        engine = env.runner.engine
        held = threading.Event()

        def hold():
            with engine.position_lock:
                engine._lock_holder = ("test-holder", "hold", time.monotonic())
                held.set()
                time.sleep(2.6)
                engine._lock_holder = None
        threading.Thread(target=hold).start()
        held.wait(1)
        eventually(lambda: env.safety.gaps, timeout=6)
        gap = env.safety.gaps[-1]
        assert gap["seconds"] > 2 and gap["lock_busy_in_gap"] >= 10 and gap["iterations_in_gap"] >= 10
        assert "gc_pauses" in gap and "sampler_late_max_seconds" in gap
        dumps = list(env.runner.settings.storage.log_path().glob("riskgap-*.log"))
        assert dumps and "test-holder" in dumps[0].read_text(encoding="utf-8")
    finally:
        env.safety.close()


# --------------------------------------------------------- runtime paths and tools
def test_runtime_paths_resolve_like_settings(tmp_path):
    from app.config.settings import load_settings
    env = tmp_path / ".env"
    env.write_text("DATA_DIR=C:/NiftyData/runtime/data\nLOG_DIR=C:/NiftyData/runtime/logs\n"
                   "RESEARCH_DIR=data/research\n", encoding="utf-8")
    config = runtime_paths.storage(env_file=env, environ={})
    settings = load_settings(env_file=env, environ={}).storage
    assert config.data_path() == settings.data_path() == Path("C:/NiftyData/runtime/data")
    assert config.log_path() == settings.log_path()
    assert config.research_path() == settings.research_path() == runtime_paths.FROZEN_RESEARCH
    assert runtime_paths.check(config)["problems"] == [] and runtime_paths.mirrored(config)
    # A moved DATA_DIR without RESEARCH_DIR would split research from the frozen VX1 path.
    split = runtime_paths.storage(env_file=env, environ={"RESEARCH_DIR": ""})
    assert runtime_paths.check(split)["problems"]
    default = runtime_paths.storage(env_file=tmp_path / "absent.env", environ={})
    assert default.research_path() == runtime_paths.FROZEN_RESEARCH and not runtime_paths.mirrored(default)


def test_in_session_readers_use_the_configured_runtime_folder():
    """No in-session reader or research writer may hard-code <project>/data."""
    files = ["scripts/claude_chart_snapshot.py", "scripts/claude_desk_score.py", "scripts/claude_desk_state.py",
             "scripts/claude_market_report.py", "scripts/claude_paper_guard.py", "scripts/claude_static_context.py",
             "scripts/claude_structure.py", "scripts/upstox_phone_auth.py", "scripts/agent_dashboard.py",
             "research/supervised_session_monitor.py", "scripts/morning_brief.py"]
    for name in files:
        text = (ROOT / name).read_text(encoding="utf-8")
        assert 'ROOT / "data"' not in text and 'ROOT / "data/' not in text, name
        assert 'PROJECT_ROOT / "data"' not in text and 'ROOT / "logs"' not in text, name
    for name in ("scripts/morning_brief.py", "research/decision/propose.py", "research/decision/quote_study.py",
                 "research/decision/data_quality.py", "research/decision/candidates_seed.py",
                 "scripts/check_flexibility.py"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert '/ "research"' not in text, name


@pytest.fixture
def mirror_env(tmp_path, monkeypatch):
    import scripts.runtime_mirror as mirror
    project = tmp_path / "project"
    runtime = tmp_path / "runtime"
    (project / "data").mkdir(parents=True)
    (runtime / "data").mkdir(parents=True)
    monkeypatch.setattr(mirror, "LEGACY_DATA", project / "data")
    monkeypatch.setattr(mirror, "PROJECT_ROOT", project)
    config = runtime_paths.storage(env_file=tmp_path / "none.env", environ={
        "DATA_DIR": str(runtime / "data"), "LOG_DIR": str(runtime / "logs"), "RESEARCH_DIR": "data/research"})
    return mirror, project, runtime, config


def test_mirror_is_append_only_for_day_files_and_never_deletes(mirror_env):
    mirror, project, runtime, config = mirror_env
    day = runtime / "data" / "2026-10-26"
    day.mkdir()
    (day / "signals.csv").write_text("h\nrow1\nrow2\n", encoding="utf-8")
    (runtime / "data" / "STOP").write_text("x", encoding="utf-8")
    (project / "data" / "2026-10-26").mkdir()
    (project / "data" / "2026-10-26" / "signals.csv").write_text("h\nrow1\n", encoding="utf-8")   # prefix
    (project / "data" / "only_in_project.txt").write_text("keep", encoding="utf-8")
    result, code = mirror.run(config=config)
    assert code == 0
    assert [c.replace("\\", "/") for c in result["data"]["copied"]] == ["2026-10-26/signals.csv"]
    assert (project / "data" / "2026-10-26" / "signals.csv").read_text() == "h\nrow1\nrow2\n"
    assert (project / "data" / "only_in_project.txt").exists()                 # never deleted
    assert not (project / "data" / "STOP").exists()                            # control file not mirrored
    (project / "data" / "2026-10-26" / "signals.csv").write_text("h\nDIFFERENT\n", encoding="utf-8")
    result, code = mirror.run(config=config)
    assert code == 2 and result["data"]["conflicts"]                           # history never overwritten
    assert (project / "data" / "2026-10-26" / "signals.csv").read_text() == "h\nDIFFERENT\n"


def test_mirror_refuses_while_the_engine_holds_its_lock(mirror_env, monkeypatch):
    from datetime import datetime as real
    from app.utils.session_lock import SessionLock
    mirror, project, runtime, config = mirror_env

    class Noon(real):
        @classmethod
        def now(cls, tz=None):
            return real(2026, 10, 26, 15, 45)
    monkeypatch.setattr(mirror, "datetime", Noon)
    lock = SessionLock(runtime / "data" / "RUNNING.lock")
    assert lock.acquire()
    try:
        result, code = mirror.run(config=config)
        assert code == 4 and result["refused"] == "ENGINE_RUNNING"
    finally:
        lock.release()
    assert mirror.run(config=config)[1] == 0


def test_prefix_copy_takes_complete_rows_only(mirror_env):
    mirror, project, runtime, config = mirror_env
    day = runtime / "data" / "2026-10-26"
    day.mkdir()
    (day / "decision_inputs.csv").write_bytes(b"h\nr1\nr2-partial")
    (day / "candles_5m.csv").write_bytes(b"h\nc1\n")
    result, code = mirror.prefix_copy("2026-10-26", config=config)
    assert code == 0 and (project / "data" / "2026-10-26" / "decision_inputs.csv").read_bytes() == b"h\nr1\n"
    (day / "decision_inputs.csv").write_bytes(b"h\nr1\nr2-partial\nr3\n")
    mirror.run(config=config)                                                   # post-session extends it
    assert (project / "data" / "2026-10-26" / "decision_inputs.csv").read_bytes() == b"h\nr1\nr2-partial\nr3\n"


def test_migration_copies_verifies_and_never_touches_the_source(tmp_path, monkeypatch):
    import scripts.migrate_runtime as migrate
    project = tmp_path / "project"
    (project / "data" / "2026-10-23").mkdir(parents=True)
    (project / "data" / "research" / "vx1_forward").mkdir(parents=True)
    (project / "logs").mkdir()
    (project / "data" / "2026-10-23" / "paper_trades.csv").write_text("h\nrow\n", encoding="utf-8")
    (project / "data" / "research" / "vx1_forward" / "forecasts.jsonl").write_text("{}\n", encoding="utf-8")
    (project / "data" / "RUNNING.lock").write_text("0", encoding="utf-8")
    (project / "logs" / "app.log").write_text("log\n", encoding="utf-8")
    monkeypatch.setattr(migrate, "LEGACY_DATA", project / "data")
    monkeypatch.setattr(migrate, "LEGACY_LOGS", project / "logs")
    monkeypatch.setattr(migrate, "_blocked", lambda now=None: "")
    target = tmp_path / "runtime"
    assert migrate.copy(target)[1] == 0
    assert (target / "data" / "2026-10-23" / "paper_trades.csv").read_text() == "h\nrow\n"
    assert not (target / "data" / "research").exists()                         # research stays put
    assert not (target / "data" / "RUNNING.lock").exists()
    assert (target / "logs" / "app.log").exists()
    assert (project / "data" / "2026-10-23" / "paper_trades.csv").exists()     # source untouched
    report, code = migrate.verify(target)
    assert code == 0 and report["target_mismatch"] == []
    assert migrate.copy(target)[1] == 5                                         # never over an earlier copy
    monkeypatch.setattr(migrate, "_blocked", lambda now=None: "MARKET_HOURS")
    assert migrate.copy(tmp_path / "other")[0]["refused"] == "MARKET_HOURS"
