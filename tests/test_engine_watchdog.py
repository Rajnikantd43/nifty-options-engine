"""Engine watchdog (9 Nov): crash detection, no second engine, capped relaunches. No network, no orders."""
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest

from app.config.settings import LiveConfig, Settings, StorageConfig
from app.utils.time_utils import IST
from scripts import engine_watchdog as wd

NOW = datetime(2026, 11, 9, 11, 0, tzinfo=IST)
CLOSE = datetime(2026, 11, 9, 15, 30, tzinfo=IST)


def facts(**overrides):
    base = dict(now=NOW, trading_day=True, close_at=CLOSE, engine_running=False, run_state="",
                exit_code=None, exit_at=None, relaunches=0, last_launch=None, gave_up=False,
                live_open=False)
    base.update(overrides)
    return wd.Facts(**base)


# ------------------------------------------------------------------ decisions

def test_a_hard_crash_is_relaunched():
    assert wd.decide(facts(run_state="RUNNING"))[0] == "relaunch"


def test_a_non_zero_exit_or_failed_start_is_relaunched():
    assert wd.decide(facts(exit_code=1, exit_at=NOW - timedelta(minutes=1)))[0] == "relaunch"


def test_a_clean_end_or_deliberate_stop_is_left_alone():
    assert wd.decide(facts(run_state="CLOSED", exit_code=0, exit_at=NOW))[0] == "none"
    assert wd.decide(facts())[0] == "none"                       # nothing ran: the 09:05 task's job


def test_never_a_second_engine():
    assert wd.decide(facts(run_state="RUNNING", engine_running=True)) == ("none", "engine running")


def test_only_inside_the_session_window():
    assert wd.decide(facts(run_state="RUNNING", trading_day=False))[0] == "none"
    assert wd.decide(facts(run_state="RUNNING", now=NOW.replace(hour=9, minute=5)))[0] == "none"
    # Too late to resume trading: never a relaunch, only the reconciling close.
    assert wd.decide(facts(run_state="RUNNING", now=CLOSE - timedelta(minutes=4)))[0] == "flatten"


def test_relaunches_are_spaced_and_capped():
    first = NOW - timedelta(minutes=1)
    assert wd.decide(facts(run_state="RUNNING", relaunches=1, last_launch=first))[1].startswith("waiting")
    assert wd.decide(facts(run_state="RUNNING", relaunches=1,
                           last_launch=NOW - timedelta(minutes=2)))[0] == "relaunch"
    assert wd.decide(facts(run_state="RUNNING", relaunches=3,
                           last_launch=NOW - timedelta(minutes=7)))[0] == "none"
    capped = facts(run_state="RUNNING", relaunches=wd.MAX_RELAUNCHES)
    assert wd.decide(capped)[0] == "flatten"                     # reconciling close, even if it looks flat
    assert wd.decide(facts(run_state="RUNNING", relaunches=wd.MAX_RELAUNCHES, gave_up=True))[0] == "none"


def test_an_old_exit_record_does_not_trigger_again_after_a_relaunch():
    launched = NOW - timedelta(minutes=10)
    assert wd.decide(facts(exit_code=1, exit_at=launched - timedelta(minutes=1), relaunches=1,
                           last_launch=launched))[0] == "none"
    assert wd.decide(facts(exit_code=1, exit_at=launched + timedelta(minutes=5), relaunches=1,
                           last_launch=launched))[0] == "relaunch"


def test_past_the_cap_an_open_live_position_is_closed_once():
    capped = dict(run_state="RUNNING", relaunches=wd.MAX_RELAUNCHES, live_open=True)
    assert wd.decide(facts(**capped))[0] == "flatten"
    assert wd.decide(facts(gave_up=True, **capped))[0] == "none"


# ------------------------------------------------- real process crash (OS level)

HOLDER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from app.utils.session_lock import SessionLock
lock = SessionLock(Path(sys.argv[1]))
assert lock.acquire()
print('locked', flush=True)
time.sleep(120)
"""


def settings_for(tmp_path):
    return Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=True))


def prime(tmp_path, state=None):
    folder = tmp_path / NOW.date().isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    calendar = {"calendar_day": NOW.date().isoformat(), "trading": True, "close_at": CLOSE.isoformat()}
    calendar.update(state or {})
    (folder / "watchdog.json").write_text(json.dumps(calendar), encoding="utf-8")
    return calendar


def manifest(tmp_path, state):
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    (runs / "r1.json").write_text(json.dumps({"run_id": "r1", "day": NOW.date().isoformat(),
                                              "started_at": NOW.isoformat(), "state": state}),
                                  encoding="utf-8")


def test_killed_engine_process_is_detected_and_a_live_one_is_never_doubled(tmp_path):
    from app.config.settings import PROJECT_ROOT
    manifest(tmp_path, "RUNNING")
    engine = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path / "RUNNING.lock"), str(PROJECT_ROOT)],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert engine.stdout.readline().strip() == "locked"
        alive = wd.gather(settings_for(tmp_path), NOW, prime(tmp_path))
        assert alive.engine_running and wd.decide(alive) == ("none", "engine running")
        engine.kill()                                            # crash injection: hard kill
        engine.wait(10)
        # Windows releases a dead process's byte-range lock asynchronously; under load
        # that can take a moment (the watchdog itself checks once a minute).
        deadline = time.monotonic() + 5
        dead = wd.gather(settings_for(tmp_path), NOW, prime(tmp_path))
        while dead.engine_running and time.monotonic() < deadline:
            time.sleep(0.2)
            dead = wd.gather(settings_for(tmp_path), NOW, prime(tmp_path))
        assert not dead.engine_running and dead.run_state == "RUNNING"
        assert wd.decide(dead)[0] == "relaunch"
    finally:
        if engine.poll() is None:
            engine.kill()


def test_run_relaunches_through_the_engine_task_spaced_and_capped(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import app.alerts.manager as alerts
    import app.config.settings as config
    manifest(tmp_path, "RUNNING")
    prime(tmp_path)
    launches, mail = [], []
    monkeypatch.setattr(config, "load_settings", lambda: settings_for(tmp_path))
    monkeypatch.setattr(wd, "relaunch", lambda: launches.append(1) or True)
    flattens = []
    monkeypatch.setattr(wd, "flatten", lambda settings, now, notify: flattens.append(now) or True)
    manager = Mock()
    manager.notify.side_effect = lambda s, b: mail.append(s)
    monkeypatch.setattr(alerts, "AlertManager", lambda settings: manager)
    moment = NOW
    for _ in range(120):                                         # two hours of minute checks, still crashed
        wd.run(moment)
        moment += timedelta(minutes=1)
    assert len(launches) == wd.MAX_RELAUNCHES
    assert len(flattens) == 1                                    # then one reconciling close, confirmed
    state = json.loads((tmp_path / NOW.date().isoformat() / "watchdog.json").read_text(encoding="utf-8"))
    assert state["relaunches"] == wd.MAX_RELAUNCHES and state["gave_up"] is True
    assert sum("relaunch" in s for s in mail) == wd.MAX_RELAUNCHES


def test_forced_close_finds_a_buy_that_reached_the_broker_but_was_never_saved(tmp_path, monkeypatch):
    """Codex round 4: the record looks flat, the broker (dry order store) holds a BUY."""
    from app.live import executor as ex
    from app.live.orders import UpstoxOrderClient
    from tests.test_live_executor import RecordingSession, paper, dry
    session = RecordingSession()
    executor, _, _, _ = dry(tmp_path, session=session, premium=150.0)
    real_save, sent = executor._save, []
    real_place = executor.orders.place

    def place(**order):
        order_id = real_place(**order)
        sent.append(order_id)
        return order_id

    def save():
        if sent:
            raise KeyboardInterrupt()                             # the process dies here
        if not executor.book.unknown_entry:                       # the note made before sending is lost too
            real_save()
    executor.orders.place, executor._save = place, save
    with pytest.raises(KeyboardInterrupt):
        executor.on_entry(paper(ask=150.0, bid=150.0))
        executor.step()
    assert not (tmp_path / "2026-11-09" / "live_state_dry.json").exists()   # the record looks flat
    assert not wd._live_open(tmp_path / "2026-11-09")
    capped = facts(run_state="RUNNING", relaunches=wd.MAX_RELAUNCHES, live_open=False)
    assert wd.decide(capped)[0] == "flatten"
    real_client = UpstoxOrderClient
    monkeypatch.setattr(ex, "UpstoxOrderClient", lambda settings: real_client(settings, session=session))
    monkeypatch.setattr(wd, "rest_quote", lambda settings: (type("C", (), {"session": type("S", (), {
        "close": lambda self: None})()})(), lambda instrument, side: 152.0))
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=True),
                        upstox_access_token="synthetic")
    assert wd.flatten(settings, datetime(2026, 11, 9, 15, 27, tzinfo=IST), lambda s, b: None) is True
    record = json.loads((tmp_path / "2026-11-09" / "live_state_dry.json").read_text(encoding="utf-8"))
    assert record["trades"][0]["note"] == ex.UNRECORDED_ENTRY and record["trades"][0]["state"] == "CLOSED"
    assert [c for c in session.calls if "/order/" in c[1]] == []


def test_flatten_holds_the_session_lock_and_never_runs_beside_an_engine(tmp_path, monkeypatch):
    from app.utils.session_lock import SessionLock
    held = SessionLock(tmp_path / "RUNNING.lock")
    assert held.acquire()
    try:
        assert wd.flatten(settings_for(tmp_path), NOW, lambda s, b: None) is False
    finally:
        held.release()


def test_scheduled_session_records_the_exit_code_for_the_watchdog():
    from app.config.settings import PROJECT_ROOT
    source = (PROJECT_ROOT / "scripts" / "scheduled_session.py").read_text(encoding="utf-8")
    assert "'engine_exit.json'" in source
    assert source.index("subprocess.run(") < source.index("_record_exit(root, now.date(), result.returncode)")
    assert source.index("except Exception as error:") < source.index("_record_exit(root, now.date(), -1)")


def test_a_start_that_fails_before_the_engine_runs_is_recorded_and_retried(tmp_path, monkeypatch):
    from scripts import scheduled_session
    monkeypatch.setattr("app.utils.time_utils.now_ist", lambda: NOW)
    scheduled_session._record_exit(tmp_path, NOW.date(), -1)
    record = json.loads((tmp_path / NOW.date().isoformat() / "engine_exit.json").read_text(encoding="utf-8"))
    assert record["returncode"] == -1
    assert wd.decide(facts(exit_code=-1, exit_at=NOW))[0] == "relaunch"


# ------------------------------------------------- Codex round 2 (9 Nov watchdog)

def test_a_crash_near_the_close_with_an_open_position_is_force_closed():
    late = CLOSE - timedelta(minutes=3)
    assert wd.decide(facts(now=late, run_state="RUNNING", live_open=True))[0] == "flatten"
    # Codex round 4: a record that looks flat is not proof (BUY sent, not saved): still reconciled.
    assert wd.decide(facts(now=late, run_state="RUNNING"))[0] == "flatten"
    assert wd.decide(facts(now=late, run_state="RUNNING", gave_up=True))[0] == "none"
    assert wd.decide(facts(now=late, run_state="CLOSED", exit_code=0, live_open=True))[0] == "none"


def test_no_action_when_the_attempt_cannot_be_recorded_first(tmp_path, monkeypatch):
    import app.config.settings as config
    import app.utils.durable_artifacts as durable
    manifest(tmp_path, "RUNNING")
    prime(tmp_path)
    launches = []
    monkeypatch.setattr(config, "load_settings", lambda: settings_for(tmp_path))
    monkeypatch.setattr(wd, "relaunch", lambda: launches.append(1) or True)

    def disk_full(path, value, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(durable, "atomic_json", disk_full)
    assert wd.run(NOW) == 1 and launches == []


def test_installer_runs_every_minute_without_overlap():
    from app.config.settings import PROJECT_ROOT
    source = (PROJECT_ROOT / "scripts" / "install_engine_watchdog.ps1").read_text(encoding="utf-8")
    assert "-RepetitionInterval (New-TimeSpan -Minutes 1)" in source
    assert "-MultipleInstances IgnoreNew" in source and "engine_watchdog.py" in source


# ------------------------------------------------- Codex round 1 (9 Nov watchdog)

def test_a_failed_forced_close_is_retried_spaced_and_bounded():
    capped = dict(run_state="RUNNING", relaunches=wd.MAX_RELAUNCHES, live_open=True)
    assert wd.decide(facts(flatten_attempts=1, last_flatten=NOW - timedelta(minutes=1), **capped))[0] == "none"
    assert wd.decide(facts(flatten_attempts=1, last_flatten=NOW - timedelta(minutes=3), **capped))[0] == "flatten"
    assert wd.decide(facts(flatten_attempts=wd.MAX_FLATTENS, **capped))[0] == "none"


def test_run_marks_the_forced_close_done_only_when_confirmed(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import app.alerts.manager as alerts
    import app.config.settings as config
    manifest(tmp_path, "RUNNING")
    prime(tmp_path, {"relaunches": wd.MAX_RELAUNCHES})
    folder = tmp_path / NOW.date().isoformat()
    (folder / "live_state.json").write_text(json.dumps({"trades": [{"state": "OPEN"}]}), encoding="utf-8")
    monkeypatch.setattr(config, "load_settings", lambda: settings_for(tmp_path))
    monkeypatch.setattr(alerts, "AlertManager", lambda settings: Mock())
    outcomes = iter([False, True])
    monkeypatch.setattr(wd, "flatten", lambda settings, now, notify: next(outcomes))
    wd.run(NOW)                                                    # lock busy / not flat
    state = json.loads((folder / "watchdog.json").read_text(encoding="utf-8"))
    assert state["gave_up"] is False and state["flatten_attempts"] == 1
    wd.run(NOW + timedelta(minutes=3))                             # confirmed flat
    state = json.loads((folder / "watchdog.json").read_text(encoding="utf-8"))
    assert state["gave_up"] is True and state["flatten_attempts"] == 2


def test_forced_close_fills_a_real_dry_position_from_rest_quotes_and_sends_nothing(tmp_path, monkeypatch):
    """Codex round 3: the watchdog's forced close on an actual DryRunOrders position."""
    from datetime import date
    from app.live import executor as ex
    from app.live.orders import UpstoxOrderClient
    from tests.test_live_executor import RecordingSession, paper, dry
    session = RecordingSession()
    executor, _, _, _ = dry(tmp_path, session=session, premium=150.0)
    executor.on_entry(paper(ask=150.0, bid=150.0))
    executor.step()
    assert executor.open_trade().state == "OPEN"
    real_client = UpstoxOrderClient
    monkeypatch.setattr(ex, "UpstoxOrderClient", lambda settings: real_client(settings, session=session))
    monkeypatch.setattr(wd, "rest_quote", lambda settings: (type("C", (), {"session": type("S", (), {
        "close": lambda self: None})()})(), lambda instrument, side: 158.0))
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=True),
                        upstox_access_token="synthetic")
    assert wd.flatten(settings, datetime(2026, 11, 9, 15, 27, tzinfo=IST), lambda s, b: None) is True
    record = json.loads((tmp_path / "2026-11-09" / "live_state_dry.json").read_text(encoding="utf-8"))
    assert record["trades"][0]["state"] == "CLOSED"
    assert [c for c in session.calls if "/order/" in c[1]] == []   # nothing sent to an order endpoint


def test_forced_close_without_a_quote_never_invents_a_fill(tmp_path, monkeypatch):
    from app.live import executor as ex
    from app.live.orders import UpstoxOrderClient
    from tests.test_live_executor import RecordingSession, paper, dry
    session = RecordingSession()
    executor, _, _, _ = dry(tmp_path, session=session, premium=150.0)
    executor.on_entry(paper(ask=150.0, bid=150.0))
    executor.step()
    real_client = UpstoxOrderClient
    monkeypatch.setattr(ex, "UpstoxOrderClient", lambda settings: real_client(settings, session=session))
    monkeypatch.setattr(wd, "rest_quote", lambda settings: (type("C", (), {"session": type("S", (), {
        "close": lambda self: None})()})(), lambda instrument, side: None))
    original = ex.LiveExecutor.close_all
    monkeypatch.setattr(ex.LiveExecutor, "close_all",
                        lambda self, reason, timeout=60.0: original(self, reason, 2))   # short test wait
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=True),
                        upstox_access_token="synthetic")
    assert wd.flatten(settings, datetime(2026, 11, 9, 15, 27, tzinfo=IST), lambda s, b: None) is False
    record = json.loads((tmp_path / "2026-11-09" / "live_state_dry.json").read_text(encoding="utf-8"))
    trade = record["trades"][0]
    assert trade["state"] == "OPEN" and trade["sold"] == 0                # nothing invented
    assert [c for c in session.calls if "/order/" in c[1]] == []


# ------------------------------------------------- Codex round 5 (9 Nov watchdog)

def test_an_unreadable_watchdog_record_never_resets_the_cap(tmp_path, monkeypatch):
    import app.config.settings as config
    manifest(tmp_path, "RUNNING")
    monkeypatch.setattr(config, "load_settings", lambda: settings_for(tmp_path))
    launches = []
    monkeypatch.setattr(wd, "relaunch", lambda: launches.append(1) or True)
    record = tmp_path / NOW.date().isoformat() / "watchdog.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("{corrupt", encoding="utf-8")              # cap reached earlier; now unreadable
    assert wd.run(NOW) == 1 and launches == []
    assert record.read_text(encoding="utf-8") == "{corrupt"       # preserved, not overwritten


# ------------------------------------------------- Codex round 6 (9 Nov watchdog)

def test_recovery_quotes_must_be_fresh():
    stamp = lambda moment: str(int(moment.timestamp() * 1000))
    assert wd.quote_fresh({"last_trade_time": stamp(NOW - timedelta(minutes=1))}, NOW)
    assert not wd.quote_fresh({"last_trade_time": stamp(NOW - timedelta(minutes=6))}, NOW)
    assert not wd.quote_fresh({}, NOW) and not wd.quote_fresh({"last_trade_time": "x"}, NOW)


def test_an_unreadable_dry_record_is_never_reported_flat(tmp_path, monkeypatch):
    from app.live import executor as ex
    from app.live.orders import UpstoxOrderClient
    from tests.test_live_executor import RecordingSession
    session = RecordingSession()
    folder = tmp_path / "2026-11-09"
    folder.mkdir(parents=True)
    (folder / "dry_orders.json").write_text("{corrupt", encoding="utf-8")
    real_client = UpstoxOrderClient
    monkeypatch.setattr(ex, "UpstoxOrderClient", lambda settings: real_client(settings, session=session))
    monkeypatch.setattr(wd, "rest_quote", lambda settings: (type("C", (), {"session": type("S", (), {
        "close": lambda self: None})()})(), lambda instrument, side: 150.0))
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=True),
                        upstox_access_token="synthetic")
    assert wd.flatten(settings, datetime(2026, 11, 9, 15, 27, tzinfo=IST), lambda s, b: None) is False
