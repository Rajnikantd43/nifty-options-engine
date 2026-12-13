"""24 Oct: recovery integrity (Codex review of engine-rc-2026-10-23.4). Synthetic
fixtures only; no network, email or broker.

Codex's two reproductions were not available in this workspace; both failures are
reproduced independently from the stated evidence and fail on rc-.4:
  1. a header-only position journal passed reconciliation although the durable
     trade ledger held a CLOSED trade;
  2. a never-persisted exit notice older than the 10-day scan disappeared.
"""
import json
import time

from app.alerts.outbox import _read, obligation_id
from tests.hardkill_child import build
from tests.test_cross_day_exit_recovery_oct24 import (
    FIXTURE_DAY, as_earlier_day, close, exits_sent, ready, resolutions, session_with_exit)
from tests.test_oct21_incident_safety import eventually

DAY = 86400


def recon(env):
    return env.runner.alerts.status()["exit_reconciliation"]


def entry_blocked(env):
    ready(env)
    snapshot = env.runner.engine.build_snapshot(env.inputs)
    return "CRITICAL_IO_UNHEALTHY" in env.safety.entry_blocks(snapshot)


def header_only_journal(root, day):
    (root / "data" / day / "position_state.csv").write_text("position_id,state_json\n", encoding="utf-8")


# ------------------------------------------------------- Codex failure 1
def test_header_only_journal_with_a_closed_ledger_trade_is_unresolved_and_blocks(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    header_only_journal(tmp_path, "2026-09-25")                  # ledger still holds the CLOSED trade
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert recon(env)["unresolved_days"] == {"2026-09-25": "JOURNAL_EMPTY"}
        assert env.runner.alerts.fault == "EXIT_RECONCILIATION_UNREADABLE" and entry_blocked(env)
    finally:
        close(env, monkeypatch)
    (tmp_path / "data" / "position_reconciliation.json").write_text(
        json.dumps({"exit_notice_days_acknowledged": ["2026-09-25"]}), encoding="utf-8")
    env = build(tmp_path, 120, monkeypatch)                      # owner reconciled the day
    try:
        assert recon(env)["unresolved_days"] == {} and not entry_blocked(env)
    finally:
        close(env, monkeypatch)


def test_contradictory_ledger_and_journal_are_unresolved(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    day = tmp_path / "data" / "2026-09-25"
    lines = (day / "position_state.csv").read_text(encoding="utf-8").splitlines()
    (day / "position_state.csv").write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")   # only OPEN
    with open(day / "paper_trades.csv", "a", encoding="utf-8") as handle:     # a trade the journal lacks
        handle.write("ghost-position" + "," * 29 + "CLOSED\n")
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert recon(env)["unresolved_days"]["2026-09-25"] in ("LEDGER_CLOSED_JOURNAL_OPEN",
                                                                "LEDGER_POSITION_NOT_IN_JOURNAL")
        # rc-.7: the journal-OPEN position is restored for monitoring (not FLAT), so
        # read the entry gate directly instead of waiting for a FLAT monitor.
        assert env.runner.alerts.fault == "EXIT_RECONCILIATION_UNREADABLE"
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in env.safety.status()["startup_blocks"]
    finally:
        close(env, monkeypatch)


def test_empty_day_with_header_only_files_owes_nothing(tmp_path, monkeypatch):
    folder = tmp_path / "data" / "2026-09-25"
    folder.mkdir(parents=True)
    (folder / "position_state.csv").write_text("position_id,state_json\n", encoding="utf-8")
    (folder / "paper_trades.csv").write_text("position_id,status\n", encoding="utf-8")
    env = build(tmp_path, 1, monkeypatch)
    try:
        assert recon(env)["unresolved_days"] == {} and not entry_blocked(env)
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------- Codex failure 2
def test_lost_exit_is_recovered_after_a_gap_longer_than_the_scan_window(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch)            # this start created the durable index
    assert exits_sent(tmp_path) == []
    env = build(tmp_path, 12 * DAY, monkeypatch)                 # next start 12 days later
    try:
        assert [r[0] for r in resolutions(env, "EXIT_NOTICE_RECREATED")] == [obligation_id(commit)]
        eventually(lambda: len(exits_sent(tmp_path)) == 1, timeout=8)
    finally:
        close(env, monkeypatch)
    env = build(tmp_path, 30 * DAY, monkeypatch)                 # and much later: SENT, nothing more
    try:
        time.sleep(1)
        assert len(exits_sent(tmp_path)) == 1 and recon(env)["sent"] == 1
    finally:
        close(env, monkeypatch)


def test_outstanding_obligation_is_never_resolved_by_age(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch)
    key = obligation_id(commit)
    env = build(tmp_path, 3 * DAY, monkeypatch)
    alerts = env.runner.alerts
    send = alerts.notifiers[0].send
    monkeypatch.setattr(alerts.notifiers[0], "send", lambda s, b: (time.sleep(30), send(s, b))[1])
    eventually(lambda: "smtp_started_at" in _read(alerts.root / f"{key}.json"), timeout=8)
    close(env, monkeypatch, drain=.1)                            # killed during SMTP: UNCERTAIN
    for days in (20, 40):
        env = build(tmp_path, days * DAY, monkeypatch)
        try:
            index = json.loads((env.runner.alerts.root / "exit_obligations.index").read_text())
            assert index["obligations"][key]["state"] == "UNCERTAIN" and key in recon(env)["uncertain"]
            time.sleep(.5)
            assert exits_sent(tmp_path) == []                    # never resent
        finally:
            close(env, monkeypatch)


def test_owner_reconciled_exit_is_closed_without_an_email(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch)
    (tmp_path / "data" / "position_reconciliation.json").write_text(
        json.dumps({"exit_notices_acknowledged": [obligation_id(commit)]}), encoding="utf-8")
    env = build(tmp_path, 2 * DAY, monkeypatch)
    try:
        time.sleep(1)
        assert recon(env)["reconciled"] == [obligation_id(commit)] and exits_sent(tmp_path) == []
    finally:
        close(env, monkeypatch)


def test_exit_of_a_pre_protocol_position_is_reported_never_emailed(tmp_path, monkeypatch):
    """Positions opened before the entry/exit notice protocol have no protocol notice
    record; their exits are listed, not announced days later (no misleading email)."""
    commit = session_with_exit(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    for path in (tmp_path / "data" / "alert_outbox").glob("*.json"):
        path.unlink()                                            # the engine of that day had no outbox
    env = build(tmp_path, 60, monkeypatch)
    try:
        time.sleep(1)
        assert recon(env)["pre_protocol"] == [obligation_id(commit)]
        assert exits_sent(tmp_path) == [] and not entry_blocked(env)
    finally:
        close(env, monkeypatch)
