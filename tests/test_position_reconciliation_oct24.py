"""24 Oct: position reconciliation (Codex audit of engine-rc-2026-10-23.5).
Synthetic fixtures only; no network, email or broker.

Codex's reproductions were not available in this workspace; both failures are
reproduced independently from the stated evidence and fail on rc-.5:
  1. an UNRESOLVED journal day disappeared after later restarts once the index
     cursor (checked_through) advanced past it;
  2. a day acknowledgement concealed an OPEN trade-ledger position whose position
     journal was empty: nothing restored, startup falsely healthy.
"""
import json
import shutil

import pytest

import app.alerts.outbox as outbox_module
from tests.hardkill_child import build
from tests.test_cross_day_exit_recovery_oct24 import (
    FIXTURE_DAY, as_earlier_day, close, ready, session_with_exit)
from tests.test_oct21_incident_safety import eventually

DAY = 86400


def recon(env):
    return env.runner.alerts.status()["exit_reconciliation"]


def blocks(env):
    # rc-.8: unresolved exposure is never FLAT; wait for a responsive monitor in any state.
    eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED", "UNRESOLVED"), timeout=5)
    return env.safety.entry_blocks(env.runner.engine.build_snapshot(env.inputs))


def assert_unresolved(env, position_id):
    status = env.safety.status()
    assert status["monitoring"] == "UNRESOLVED" and status["healthy"] is False
    assert status["exposure"]["state"] == "UNRESOLVED" and any(position_id in k for k in status["exposure"]["positions"])
    assert status["exposure"]["last_stop_evaluation_at"] is None          # no stop was ever evaluated


def header_only(root, day):
    (root / "data" / day / "position_state.csv").write_text("position_id,state_json\n", encoding="utf-8")


def reconciliation(root, document):
    (root / "data" / "position_reconciliation.json").write_text(json.dumps(document), encoding="utf-8")


def session_left_open(root, monkeypatch):
    """A real session that opens a paper position and stops with it still OPEN."""
    env = build(root, 1, monkeypatch)
    try:
        ready(env)
        assert env.runner.engine.run_cycle(env.inputs).alert_sent
        position_id = env.runner.engine.position.position_id
        eventually(lambda: not env.runner.journal.unresolved())
    finally:
        close(env, monkeypatch, drain=.1)
        monkeypatch.undo()
    return position_id


# ------------------------------------------------------------ Codex failure 1
def test_unresolved_day_survives_cursor_advance_and_repeated_restarts(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    header_only(tmp_path, "2026-09-25")                         # ledger keeps its CLOSED trade
    for offset in (60, 2 * DAY, 15 * DAY, 40 * DAY):           # the cursor passes the day, then the window
        env = build(tmp_path, offset, monkeypatch)
        try:
            assert recon(env)["unresolved_days"] == {"2026-09-25": "JOURNAL_EMPTY"}, offset
            assert "CRITICAL_IO_UNHEALTHY" in blocks(env)
            index = json.loads((env.runner.alerts.root / "exit_obligations.index").read_text())
            assert "2026-09-25" in index["unresolved_days"]
        finally:
            close(env, monkeypatch)


def test_unresolved_day_clears_only_when_objectively_resolved(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    journal = tmp_path / "data" / "2026-09-25" / "position_state.csv"
    good = journal.read_bytes()
    header_only(tmp_path, "2026-09-25")
    env = build(tmp_path, 15 * DAY, monkeypatch)
    close(env, monkeypatch)
    journal.write_bytes(good)                                   # the journal is repaired
    env = build(tmp_path, 16 * DAY, monkeypatch)
    try:
        assert recon(env)["unresolved_days"] == {} and recon(env)["resolved_days"] == ["2026-09-25"]
        assert "CRITICAL_IO_UNHEALTHY" not in blocks(env)
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------------ Codex failure 2
def test_acknowledgement_never_conceals_an_open_ledger_position(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    header_only(tmp_path, "2026-09-25")                         # journal empty, ledger says OPEN
    reconciliation(tmp_path, {"exit_notice_days_acknowledged": ["2026-09-25"]})
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert recon(env)["open_unverified"] == {"2026-09-25": [position_id]}
        assert recon(env)["unresolved_days"] == {"2026-09-25": "JOURNAL_EMPTY"}   # ack did not apply
        assert "LEDGER_OPEN_POSITION_UNVERIFIED" in env.safety.status()["startup_blocks"]
        assert "LEDGER_OPEN_POSITION_UNVERIFIED" in blocks(env)
        assert env.runner.engine.position is None              # nothing invented, nothing closed
        assert_unresolved(env, position_id)
    finally:
        close(env, monkeypatch)
    # rc-.7: a per-position note is not proof of closure either; it is rejected.
    for record in ({"resolution": "closed manually, verified 2026-09-26"},
                   {"status": "OPEN", "resolution": None}, {"status": "CLOSED"}, {},
                   {"status": "CLOSED", "evidence": {"day": "2026-09-25"}}):    # no CLOSED in that journal
        reconciliation(tmp_path, {"exit_notice_days_acknowledged": ["2026-09-25"], position_id: record})
        env = build(tmp_path, 120, monkeypatch)
        try:
            assert position_id in env.safety.status()["invalid_reconciliation"], record
            assert recon(env)["open_unverified"] == {"2026-09-25": [position_id]}, record
            assert "LEDGER_OPEN_POSITION_UNVERIFIED" in env.safety.status()["startup_blocks"], record
            assert env.runner.engine.position is None
        finally:
            close(env, monkeypatch)


def test_open_ledger_position_missing_from_todays_journal_blocks_without_inventing_state(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    header_only(tmp_path, FIXTURE_DAY)                          # same day: journal lost, ledger OPEN
    (tmp_path / "data" / "safety_session.json").unlink(missing_ok=True)
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert recon(env)["open_unverified"] == {FIXTURE_DAY: [position_id]}
        assert "LEDGER_OPEN_POSITION_UNVERIFIED" in blocks(env)
        assert env.runner.engine.position is None
        assert_unresolved(env, position_id)
    finally:
        close(env, monkeypatch)


def test_verified_open_position_in_an_earlier_journal_is_not_flagged_as_ledger_conflict(tmp_path, monkeypatch):
    """A journal that does hold the OPEN position is evidence enough for this check;
    the existing earlier-day guard (PRIOR_DAY_POSITION_UNRESOLVED) still applies."""
    session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert recon(env)["open_unverified"] == {}
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in env.safety.status()["startup_blocks"]
    finally:
        close(env, monkeypatch)


# --------------------------------------------------------- crash and long age
def test_crash_while_persisting_the_index_loses_no_problem(tmp_path, monkeypatch):
    session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    header_only(tmp_path, "2026-09-25")
    real = outbox_module.atomic_json

    def crash_on_index(path, doc):
        if str(path).endswith("exit_obligations.index"):
            raise OSError("killed while writing the index")
        return real(path, doc)
    monkeypatch.setattr(outbox_module, "atomic_json", crash_on_index)
    with pytest.raises(OSError):
        build(tmp_path, 60, monkeypatch)
    monkeypatch.setattr(outbox_module, "atomic_json", real)
    env = build(tmp_path, 15 * DAY, monkeypatch)
    try:
        assert recon(env)["unresolved_days"] == {"2026-09-25": "JOURNAL_EMPTY"}
    finally:
        close(env, monkeypatch)
