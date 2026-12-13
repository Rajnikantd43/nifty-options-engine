"""Watcher operations: the daily research chain runs once, after the session ends;
a stale collector is restarted (not one stopped on purpose). No real process starts."""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import early_alerts as watcher  # noqa: E402
from app.utils.time_utils import IST  # noqa: E402

DAY = datetime(2026, 10, 15, tzinfo=IST)


def settings_at(tmp_path):
    return SimpleNamespace(storage=SimpleNamespace(data_path=lambda: tmp_path))


def test_predict_runs_once_and_post_session_waits_for_the_session_end(tmp_path, monkeypatch):
    calls = []
    replies = {"research.learning_loop": "ok\nLearning: NO_EDGE_FOUND; walk-forward",
               "research.factory.run": "ok\nFactory: 4 ideas today (IS_FAIL)"}
    monkeypatch.setattr(watcher, "run_job", lambda args, timeout=900: (calls.append(args) or (
        0, next((text for key, text in replies.items() if key in args), "ok\nEngine trades: 1, net 10"))))
    settings, state = settings_at(tmp_path), {}
    watcher.daily_jobs(settings, state, DAY.replace(hour=9, minute=48))
    watcher.daily_jobs(settings, state, DAY.replace(hour=9, minute=49))
    assert [c for c in calls if "--predict" in c] == [["-m", "research.forward_dw", "--predict", "--day", "2026-10-15"]]
    assert watcher.daily_jobs(settings, state, DAY.replace(hour=15, minute=50)) == []      # no session end yet
    folder = tmp_path / "2026-10-15"
    folder.mkdir()
    # 16 Oct: a mid-day restart's shutdown row is not the end of the session.
    (folder / "system_events.csv").write_text(
        "t,level,c,event\n2026-10-15T10:12:03+05:30,INFO,shutdown,session ended,cycles=11\n", encoding="utf-8")
    assert watcher.daily_jobs(settings, state, DAY.replace(hour=15, minute=50, second=30)) == []
    with (folder / "system_events.csv").open("a", encoding="utf-8") as handle:
        handle.write("2026-10-15T15:40:10+05:30,INFO,shutdown,session ended,cycles=66\n")
    (alert,) = watcher.daily_jobs(settings, state, DAY.replace(hour=15, minute=51))
    assert alert["kind"] == "OPS" and "all OK" in alert["subject"]
    assert {"mirror", "postmortem", "dw_score", "orderflow_bars", "daywalk", "market_evidence", "history_index",
            "vx1_score", "learning", "factory", "thesis_score", "mirror_after"} == set(state["jobs"]["post_session"]["results"])
    assert ["-m", "research.market_evidence_outcomes", "--day", "2026-10-15"] in calls       # 6 Nov
    order = list(state["jobs"]["post_session"]["results"])
    assert order.index("orderflow_bars") < order.index("market_evidence")                 # needs its futures bars
    assert ["-m", "research.stage_official_month", "--month", "2026-10"] in calls
    assert ["-m", "research.learning_loop", "--day", "2026-10-15"] in calls
    assert ["-m", "research.factory.run", "--day", "2026-10-15"] in calls
    assert "Learning: NO_EDGE_FOUND" in alert["body"] and "Engine trades: 1" in alert["body"]
    assert "Factory: 4 ideas today" in alert["body"]
    assert watcher.daily_jobs(settings, state, DAY.replace(hour=16)) == []                  # once per day


def post_session(tmp_path, monkeypatch, marker=None, job=None):
    monkeypatch.setattr(watcher, "run_job", lambda args, timeout=900: (0, "ok"))
    monkeypatch.setattr(watcher, "EVIDENCE_JOBS", tmp_path / "jobs")
    folder = tmp_path / "2026-10-15"
    folder.mkdir()
    (folder / "system_events.csv").write_text(
        "t,level,c,event\n2026-10-15T15:40:10+05:30,INFO,shutdown,session ended,cycles=66\n", encoding="utf-8")
    if marker is not None:
        (tmp_path / "safety_session.json").write_text(json.dumps(marker), encoding="utf-8")
    if job is not None:
        (tmp_path / "jobs").mkdir()
        (tmp_path / "jobs" / "2026-10-15.json").write_text(json.dumps(job), encoding="utf-8")
    state = {"jobs": {"dw_predict": {}}}
    before = (tmp_path / "safety_session.json").read_bytes() if marker is not None else None
    (alert,) = watcher.daily_jobs(settings_at(tmp_path), state, DAY.replace(hour=15, minute=51))
    if marker is not None:
        assert (tmp_path / "safety_session.json").read_bytes() == before            # read only
    return alert, state


def test_post_session_alert_reports_an_unclean_close_beside_ok_jobs(tmp_path, monkeypatch):
    # Review R7: 29 Oct jobs were "all OK" while the session itself had not closed cleanly.
    alert, state = post_session(tmp_path, monkeypatch, marker={
        "started_at": "2026-10-15T09:05:08+05:30", "state": "UNRESOLVED", "reasons": ["EXTERNAL_FAULTED"],
        "exposure_unresolved": False}, job={"state": "FAILED", "error_detail": "Latest run has incomplete producers"})
    assert alert["subject"] == "Post-session jobs 2026-10-15: all OK; session close NOT CLEAN"
    assert "Session close marker: UNRESOLVED (EXTERNAL_FAULTED); exposure flat or resolved" in alert["body"]
    assert "Strict evidence: FAILED (Latest run has incomplete producers)" in alert["body"]
    assert state["jobs"]["post_session"]["finality"]["clean"] is False


def test_post_session_alert_says_clean_only_with_clean_marker_and_complete_evidence(tmp_path, monkeypatch):
    # The exact shape LiveSafety.close() writes for a clean session (Codex release review).
    alert, _ = post_session(tmp_path, monkeypatch, marker={
        "state": "CLEAN", "closed_at": "2026-10-15T15:40:08.848715+05:30"}, job={"state": "COMPLETE"})
    assert alert["subject"].endswith("all OK; session close CLEAN")
    assert "Session close marker: CLEAN; exposure flat" in alert["body"]


def test_clean_marker_with_failed_evidence_is_not_clean(tmp_path, monkeypatch):
    alert, _ = post_session(tmp_path, monkeypatch, marker={
        "state": "CLEAN", "closed_at": "2026-10-15T15:40:08+05:30"}, job={"state": "FAILED", "error": "ValueError"})
    assert alert["subject"].endswith("NOT CLEAN") and "Strict evidence: FAILED (ValueError)" in alert["body"]


def test_a_stale_armed_or_missing_marker_is_never_reported_clean(tmp_path, monkeypatch):
    alert, _ = post_session(tmp_path, monkeypatch, marker={
        "state": "CLEAN", "closed_at": "2026-10-14T15:40:08+05:30"}, job={"state": "COMPLETE"})
    assert alert["subject"].endswith("NOT CLEAN") and "not for this session" in alert["body"]


def test_an_armed_marker_reports_unresolved_exposure(tmp_path, monkeypatch):
    # ARMED = the engine never closed the session (still running or killed).
    alert, _ = post_session(tmp_path, monkeypatch, marker={
        "state": "ARMED", "started_at": "2026-10-15T09:05:08+05:30"}, job={"state": "COMPLETE"})
    assert alert["subject"].endswith("NOT CLEAN")
    assert "Session close marker: ARMED; exposure UNRESOLVED" in alert["body"]


def test_no_marker_file_is_never_reported_clean(tmp_path, monkeypatch):
    alert, _ = post_session(tmp_path, monkeypatch, job={"state": "COMPLETE"})
    assert alert["subject"].endswith("NOT CLEAN") and "missing or not for this session" in alert["body"]


def test_vx1_binding_is_skipped_when_the_history_refresh_failed(tmp_path, monkeypatch):
    """CM10: no outcome binding from stale or missing official bars."""
    calls = []

    def run(args, timeout=900):
        calls.append(args)
        return (2, "token expired") if "research.stage_official_month" in args else (0, "ok")
    monkeypatch.setattr(watcher, "run_job", run)
    folder = tmp_path / "2026-10-15"
    folder.mkdir()
    (folder / "system_events.csv").write_text(
        "t,level,c,event\n2026-10-15T15:40:10+05:30,INFO,shutdown,session ended,cycles=66\n", encoding="utf-8")
    state = {"jobs": {"dw_predict": {}}}
    (alert,) = watcher.daily_jobs(settings_at(tmp_path), state, DAY.replace(hour=15, minute=51))
    results = state["jobs"]["post_session"]["results"]
    assert results["vx1_score"]["rc"] == "SKIPPED" and "some FAILED" in alert["subject"]
    assert not any("research.decision.vx1_forward" in c for c in calls)


def test_a_stale_collector_is_restarted_but_a_deliberate_stop_is_respected(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "intel_dir", lambda: tmp_path)
    launched = []
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: launched.append(a))
    now = DAY.replace(hour=11)
    (tmp_path / "collector_status.json").write_text(json.dumps(
        {"state": "RUNNING", "updated_at": (now - timedelta(seconds=30)).isoformat()}), encoding="utf-8")
    assert watcher.supervise_collector({}, now) == [] and launched == []
    (tmp_path / "collector_status.json").write_text(json.dumps(
        {"state": "STOPPED", "updated_at": (now - timedelta(hours=4)).isoformat()}), encoding="utf-8")
    state = {}
    assert watcher.supervise_collector(state, now) == []                                  # first stale read: wait
    (alert,) = watcher.supervise_collector(state, now + timedelta(seconds=61))
    assert "restart launched" in alert["subject"] and len(launched) == 1
    assert watcher.supervise_collector(state, now + timedelta(minutes=5)) == []           # 15-min spacing
    (tmp_path / "STOP").write_text("", encoding="utf-8")
    assert watcher.supervise_collector({}, now + timedelta(hours=1)) == [] and len(launched) == 1


def test_idle_sleep_blocked_only_in_the_weekday_trading_window():
    fri = datetime(2026, 10, 16, tzinfo=IST)
    assert watcher.awake_wanted(fri.replace(hour=7)) and watcher.awake_wanted(fri.replace(hour=16, minute=29))
    assert not watcher.awake_wanted(fri.replace(hour=6, minute=59))
    assert not watcher.awake_wanted(fri.replace(hour=16, minute=30))
    assert not watcher.awake_wanted(datetime(2026, 10, 17, 10, tzinfo=IST))          # Saturday


def test_a_sleep_in_market_hours_is_reported_once_after_the_network_delay():
    fri, state = datetime(2026, 10, 16, tzinfo=IST), {}
    watcher.note_gap(state, fri.replace(hour=14, minute=44), fri.replace(hour=14, minute=44, second=20))
    assert "sleeps" not in state                                                  # normal 20 s poll
    woke = fri.replace(hour=17, minute=44, second=30)
    watcher.note_gap(state, fri.replace(hour=14, minute=44, second=20), woke)
    assert watcher.sleep_alerts(state, woke) == []                                 # wait for the network
    (alert,) = watcher.sleep_alerts(state, woke + timedelta(seconds=91))
    assert alert["kind"] == "OPS" and "ASLEEP 14:44-17:44" in alert["subject"]
    assert "about 10 scheduled" in alert["body"]                                   # 14:44:20 .. 15:35
    assert watcher.sleep_alerts(state, woke + timedelta(minutes=5)) == []           # once


def test_overnight_sleep_is_recorded_but_not_emailed():
    state = {}
    night = datetime(2026, 10, 16, 23, 51, tzinfo=IST)
    watcher.note_gap(state, night, night + timedelta(hours=3))
    assert watcher.sleep_alerts(state, night + timedelta(hours=4)) == [] and len(state["sleeps"]) == 1


def test_failed_email_is_retried_until_due():
    state, now = {}, DAY.replace(hour=17, minute=44)
    watcher.queue_retry(state, {"key": "ops:post_session", "subject": "s", "body": "b", "kind": "OPS"}, now)
    assert watcher.due_retries(state, now + timedelta(seconds=60)) == []
    (due,) = watcher.due_retries(state, now + timedelta(seconds=121))
    assert due["alert"]["key"] == "ops:post_session" and state["retry"] == []


def test_vx1_forward_step_runs_only_in_its_window_and_never_raises(monkeypatch):
    from research.decision import vx1_forward
    calls = []
    monkeypatch.setattr(vx1_forward, "step", lambda settings, now: calls.append(now) or 1)
    state = {}
    watcher.vx1_forward_step(None, state, DAY.replace(hour=10, minute=19))
    watcher.vx1_forward_step(None, state, DAY.replace(hour=14, minute=15))
    assert calls == []
    watcher.vx1_forward_step(None, state, DAY.replace(hour=11))
    assert len(calls) == 1 and state["vx1_records"] == 1

    def boom(settings, now):
        raise OSError("file busy")
    monkeypatch.setattr(vx1_forward, "step", boom)
    watcher.vx1_forward_step(None, state, DAY.replace(hour=11, minute=1))
    assert state["vx1_errors"] == 1 and "OSError" in state["vx1_last_error"]

def test_stage_months_cover_the_previous_month_in_the_first_week():
    from datetime import date
    from research.stage_official_month import months_to_stage
    assert watcher.stage_months(date(2026, 10, 21)) == ["2026-10"]
    assert watcher.stage_months(date(2026, 11, 2)) == ["2026-10", "2026-11"]   # 30/31 Oct still staged
    assert watcher.stage_months(date(2026, 11, 9)) == ["2026-11"]
    for d in (date(2026, 10, 21), date(2026, 11, 2), date(2027, 1, 4)):
        assert watcher.stage_months(d) == months_to_stage(d)


def test_stage_official_month_only_writes_staging(tmp_path, monkeypatch):
    from datetime import date as d
    from types import SimpleNamespace
    from research import download_history as dh, stage_official_month as som
    monkeypatch.setattr(dh, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(som.time, "sleep", lambda s: None)
    asked = []
    client = SimpleNamespace(historical_candles=lambda key, unit, n, last, first: asked.append((key, last, first))
                             or [["2026-10-30T09:15:00+05:30", 1, 2, 0.5, 1.5, 0, 0]])
    lines = som.stage_month(client, "2026-10", "NSE_INDEX|India VIX", d(2026, 11, 2))
    assert [a[1:] for a in asked] == [(d(2026, 10, 31), d(2026, 10, 1))] * 2      # whole month, both keys
    assert len(lines) == 2 and not (tmp_path / "index").exists()
    assert len(list((tmp_path / "staging" / "index").glob("*_5m_2026-10__*.csv"))) == 2

def test_clean_marker_reports_a_recovered_external_fault(tmp_path, monkeypatch):
    # 2 Nov: a chain timeout followed by a successful fetch closes CLEAN but stays visible.
    alert, _ = post_session(tmp_path, monkeypatch, marker={
        "state": "CLEAN", "closed_at": "2026-10-15T15:40:08+05:30",
        "recovered_faults": [{"lane": "external", "fault": "DEADLINE_EXCEEDED", "fault_events": 2}]},
        job={"state": "COMPLETE"})
    assert alert["subject"].endswith("all OK; session close CLEAN")
    assert ("Recovered during the session (entries were halted meanwhile): external DEADLINE_EXCEEDED x2"
            in alert["body"])
