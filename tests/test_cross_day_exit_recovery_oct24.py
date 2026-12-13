"""24 Oct: exit-notice obligations recovered across trading days (Codex review of
engine-rc-2026-10-23.3). Synthetic fixtures only; no network, email or broker.

Codex's next-day hard-kill reproduction was not available in this workspace. The
acceptance test below reproduces the stated failure independently: a real paper
session exits durably while its exit-notice write is killed, the day's journal is
that of an earlier trading day (Friday), and the engine restarts on a later day.
On engine-rc-2026-10-23.3 the restart reads only today's journal and the notice
is never recovered; it must now be recovered exactly once.
"""
import csv
import json
import shutil
import time
from datetime import date

from app.alerts.outbox import _read, obligation_id
from app.market_data.models import Tick
from tests.hardkill_child import build, sent_subjects
from tests.test_oct21_incident_safety import eventually

FIXTURE_DAY = "2026-09-28"          # the fixture engine's journal day (a Monday)


def ready(env):
    eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED"), timeout=5)


def close(env, monkeypatch, drain=.5):
    monkeypatch.setattr("app.engine.live_safety.NOTIFY_DRAIN_SECONDS", drain)
    env.safety.close()


def exits_sent(root):
    return [s for s in sent_subjects(root) if "exit" in s.lower()]


def session_with_exit(root, monkeypatch, notice="lost"):
    """One real session that opens and stops out a paper position. notice:
    "lost"  the exit-notice write is killed (never persisted, never retried);
    "sent"  the exit notice is delivered normally."""
    env = build(root, 1, monkeypatch)
    try:
        ready(env)
        alerts = env.runner.alerts
        result = env.runner.engine.run_cycle(env.inputs)
        assert result.alert_sent
        position = env.runner.engine.position
        eventually(lambda: not env.runner.journal.unresolved())
        eventually(lambda: len(sent_subjects(root)) == 1, timeout=5)
        if notice == "lost":
            monkeypatch.setattr(alerts, "_persist_obligation", lambda key, doc: None)
            monkeypatch.setattr(alerts, "_retry_obligations", lambda rows: None)
        env.runner.state.on_tick(Tick(env.runner.settings.instruments.underlying_key, env.now[0],
                                      position.plan.stop - 10))
        env.runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))
        eventually(lambda: any(not json.loads(r["state_json"])["position"]["is_open"]
                               for r in env.runner.journal.target.store.read("position_state.csv")), timeout=5)
        if notice == "sent":
            eventually(lambda: len(exits_sent(root)) == 1, timeout=8)
        commit = {"position_id": position.position_id, "is_open": False, "remaining_quantity": 0}
    finally:
        close(env, monkeypatch, drain=.1)
        monkeypatch.undo()
    return commit


def as_earlier_day(root, day):
    """The finished session's journal becomes that of an earlier trading day."""
    data = root / "data"
    shutil.move(str(data / FIXTURE_DAY), str(data / day))
    (data / "safety_session.json").unlink(missing_ok=True)       # a clean earlier close
    index = data / "alert_outbox" / "exit_obligations.index"
    if index.exists():                                           # that session's start checked up to the day before
        from datetime import date as _date, timedelta as _td
        document = json.loads(index.read_text(encoding="utf-8"))
        document["checked_through"] = (_date.fromisoformat(day) - _td(days=1)).isoformat()
        index.write_text(json.dumps(document), encoding="utf-8")


def resolutions(env, kind):
    return [r for r in env.runner.alerts.restart_resolutions if r[2] == kind]


# ------------------------------------------------------------------ acceptance
def test_friday_exit_whose_notice_was_lost_is_recovered_on_monday(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch)
    assert exits_sent(tmp_path) == []
    as_earlier_day(tmp_path, "2026-09-25")                       # Friday; Monday restart
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert len(resolutions(env, "EXIT_NOTICE_RECREATED")) == 1
        eventually(lambda: len(exits_sent(tmp_path)) == 1, timeout=8)
        assert "RECOVERED" in exits_sent(tmp_path)[0]
        path = env.runner.alerts.root / f"{obligation_id(commit)}.json"
        # DELIVERED is written after the (fake) SMTP returns; wait for it, do not skip it.
        eventually(lambda: _read(path)["state"] == "DELIVERED", timeout=5)
        record = _read(path)
        assert record["commit"] == commit and record["state"] == "DELIVERED"
        status = env.runner.alerts.status()["exit_reconciliation"]
        assert status["window"] == ["2026-09-18", FIXTURE_DAY] and status["recreated"] == [obligation_id(commit)]
    finally:
        close(env, monkeypatch)
    env = build(tmp_path, 120, monkeypatch)                      # duplicate startup: nothing more
    try:
        time.sleep(1)
        assert len(exits_sent(tmp_path)) == 1 and not resolutions(env, "EXIT_NOTICE_RECREATED")
        assert env.runner.alerts.status()["exit_reconciliation"]["sent"] == 1
    finally:
        close(env, monkeypatch)


def test_holiday_spanning_restart_inside_the_window_and_bounded_outside_it(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-21")                       # 7 days earlier (holidays between)
    env = build(tmp_path, 60, monkeypatch)
    try:
        eventually(lambda: len(exits_sent(tmp_path)) == 1, timeout=8)
    finally:
        close(env, monkeypatch)
    other = tmp_path / "older"
    session_with_exit(other, monkeypatch)
    as_earlier_day(other, "2026-09-10")                          # beyond the 10-day lookback
    env = build(other, 60, monkeypatch)
    try:
        # rc-.5 (Codex review of rc-.4): the durable index cursor reaches days beyond
        # the lookback window, so an older lost exit is recovered, not dropped.
        eventually(lambda: len(exits_sent(other)) == 1, timeout=8)
        assert len(resolutions(env, "EXIT_NOTICE_RECREATED")) == 1
    finally:
        close(env, monkeypatch)


def test_previously_sent_exit_is_not_resent(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    outbox = tmp_path / "data" / "alert_outbox"
    archive = outbox / "archive" / "2026-09-25"
    archive.mkdir(parents=True)
    for path in outbox.glob("*.json"):                           # as the Monday start archives Friday
        shutil.move(str(path), str(archive / path.name))
    env = build(tmp_path, 60, monkeypatch)
    try:
        time.sleep(1)
        assert len(exits_sent(tmp_path)) == 1
        status = env.runner.alerts.status()["exit_reconciliation"]
        assert status["sent"] == 1 and not status["recreated"] and not status["requeued"]
    finally:
        close(env, monkeypatch)


def _park_exit_record(root, commit, day, **fields):
    folder = root / "data" / "alert_outbox" / "unresolved" / day
    folder.mkdir(parents=True, exist_ok=True)
    key = obligation_id(commit)
    doc = {"id": key, "kind": "EXIT", "commit": commit, "subject": "[PAPER] NIFTY CALL exit - STOP_LOSS",
           "body": "b", "created_at": time.time() - 3 * 86400, **fields}
    (folder / f"{key}.json").write_text(json.dumps(doc), encoding="utf-8")
    return folder / f"{key}.json"


def test_uncertain_exit_from_an_earlier_day_is_reported_never_resent(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    parked = _park_exit_record(tmp_path, commit, "2026-09-25", state="SENDING", send_protocol=2,
                               smtp_started_at=time.time() - 3 * 86400)
    env = build(tmp_path, 60, monkeypatch)
    try:
        time.sleep(1)
        assert exits_sent(tmp_path) == [] and parked.exists()
        assert resolutions(env, "UNCERTAIN_NOT_RESENT")
        assert env.runner.alerts.status()["exit_reconciliation"]["uncertain"] == [obligation_id(commit)]
    finally:
        close(env, monkeypatch)


def test_known_unsent_exit_from_an_earlier_day_is_requeued_once_with_its_id(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    parked = _park_exit_record(tmp_path, commit, "2026-09-25", state="FAILED", failed_at=time.time() - 3 * 86400)
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert not parked.exists() and len(resolutions(env, "EXIT_NOTICE_REQUEUED")) == 1
        eventually(lambda: len(exits_sent(tmp_path)) == 1, timeout=8)
        path = env.runner.alerts.root / f"{obligation_id(commit)}.json"
        eventually(lambda: _read(path)["state"] == "DELIVERED", timeout=5)   # written after SMTP returns
        assert _read(path)["carry_day"] == date.today().isoformat()
    finally:
        close(env, monkeypatch)
    env = build(tmp_path, 120, monkeypatch)                      # same-day restart: not re-archived, not resent
    try:
        time.sleep(1)
        assert len(exits_sent(tmp_path)) == 1
        assert (env.runner.alerts.root / f"{obligation_id(commit)}.json").exists()
    finally:
        close(env, monkeypatch)


def test_corrupt_or_missing_journal_fails_visibly_until_acknowledged(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    data = tmp_path / "data"
    (data / "2026-09-25" / "position_state.csv").write_text("position_id,state_json\nx,{not json\n",
                                                            encoding="utf-8")
    missing = data / "2026-09-24"
    missing.mkdir()
    (missing / "paper_trades.csv").write_text("position_id,status\np,CLOSED\n", encoding="utf-8")
    env = build(tmp_path, 60, monkeypatch)
    try:
        alerts = env.runner.alerts
        assert alerts.fault == "EXIT_RECONCILIATION_UNREADABLE" and not alerts.healthy()
        assert alerts.status()["exit_reconciliation"]["unreadable"] == ["2026-09-24", "2026-09-25"]
        # rc-.8: an unreadable earlier-day journal leaves exposure UNRESOLVED (never FLAT).
        eventually(lambda: env.safety.status()["monitoring"] == "UNRESOLVED", timeout=5)
        status = env.safety.status()
        assert status["healthy"] is False and status["exposure"]["cause"] == "PRIOR_DAY_JOURNAL_UNREADABLE"
        snapshot = env.runner.engine.build_snapshot(env.inputs)
        assert "CRITICAL_IO_UNHEALTHY" in env.safety.entry_blocks(snapshot)
    finally:
        close(env, monkeypatch)
    (data / "position_reconciliation.json").write_text(
        json.dumps({"exit_notice_days_acknowledged": ["2026-09-24", "2026-09-25"]}), encoding="utf-8")
    env = build(tmp_path, 120, monkeypatch)
    try:
        assert env.runner.alerts.fault != "EXIT_RECONCILIATION_UNREADABLE"
        assert env.runner.alerts.status()["exit_reconciliation"]["unreadable"] == []
    finally:
        close(env, monkeypatch)


def test_many_owed_exits_are_reconstructed_and_sent_once_under_a_busy_queue(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    path = tmp_path / "data" / "2026-09-25" / "position_state.csv"
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    closed = [r for r in rows if not json.loads(r["state_json"])["position"]["is_open"]][-1]
    with open(path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        for n in range(20):                                      # more owed notices than lane slots
            state = json.loads(closed["state_json"])
            state["position"]["position_id"] = f"{closed['position_id']}-{n}"
            writer.writerow([state["position"]["position_id"], json.dumps(state)])
            # Each cloned position is a protocol position: its entry notice was delivered.
            pid = state["position"]["position_id"]
            entry = {"id": f"entry-{n}", "kind": "ENTRY", "state": "DELIVERED", "subject": "entry", "body": "",
                     "created_at": time.time(), "commit": {"position_id": pid, "is_open": True,
                                                           "remaining_quantity": state["position"]["quantity"]}}
            folder = tmp_path / "data" / "alert_outbox" / "archive" / "2026-09-25"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"entry-{n}.json").write_text(json.dumps(entry), encoding="utf-8")
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert len(resolutions(env, "EXIT_NOTICE_RECREATED")) == 21
        eventually(lambda: len(exits_sent(tmp_path)) == 21, timeout=30)
        time.sleep(.5)
        assert len(exits_sent(tmp_path)) == 21
        assert env.safety.status()["max_check_interval_seconds"] < 1.0      # risk worker unaffected
    finally:
        close(env, monkeypatch)
