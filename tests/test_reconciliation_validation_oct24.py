"""24 Oct: per-position reconciliation is validated by value (Codex review of
engine-rc-2026-10-23.6). Synthetic fixtures only; no network, email or broker.

Codex's reproduction was not available in this workspace; the reported record
{"status": "OPEN", "resolution": null} is reproduced independently: on rc-.6 its
mere presence cleared the earlier-day OPEN position and the entry block.
"""
import csv
import json
from dataclasses import replace

from app.engine.live_safety import prior_open_positions, validate_reconciliation
from app.market_data.models import Tick
from app.storage.position_codec import encode
from tests.hardkill_child import build
from tests.test_cross_day_exit_recovery_oct24 import as_earlier_day, close, session_with_exit
from tests.test_oct21_incident_safety import eventually
from tests.test_position_reconciliation_oct24 import reconciliation, session_left_open

DAY = 86400


def startup_blocks(env):
    return env.safety.status()["startup_blocks"]


def fresh_quotes(env, position, spot=None, premium=None):
    runner = env.runner
    runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, env.now[0],
                              spot if spot is not None else position.entry_spot))
    price = premium if premium is not None else position.entry_premium
    runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], price, bid_price=price))


def journal_row(root, day, position):
    folder = root / "data" / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "position_state.csv"
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if new:
            writer.writerow(("position_id", "state_json"))
        writer.writerow((position.position_id, encode(position)))


def open_position_of(root, day):
    with open(root / "data" / day / "position_state.csv", newline="", encoding="utf-8") as handle:
        from app.storage.position_codec import decode
        return [decode(r["state_json"]) for r in csv.DictReader(handle)][-1]


# --------------------------------------------------------------- reproduction
def test_open_null_resolution_record_never_clears_an_open_position(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")                       # the journal holds it OPEN
    reconciliation(tmp_path, {position_id: {"status": "OPEN", "resolution": None}})
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert env.safety.status()["invalid_reconciliation"] == {position_id: "UNSUPPORTED_STATUS"}
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in startup_blocks(env)
        assert env.runner.engine.position is not None and env.runner.engine.position.position_id == position_id
    finally:
        close(env, monkeypatch)


# ------------------------------------------------------------ record validation
def test_record_validation_by_value(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch, notice="sent")
    closed_id = commit["position_id"]
    as_earlier_day(tmp_path, "2026-09-25")
    data = tmp_path / "data"
    cases = {
        "a": None, "b": {}, "c": {"status": None}, "d": {"status": "open"}, "e": {"status": "CLOSED"},
        "f": {"status": "CLOSED", "evidence": {"day": "yesterday"}},
        "g": {"status": "CLOSED", "evidence": {"day": "2026-09-25"}},          # no such position there
    }
    reconciliation(tmp_path, {**cases, closed_id: {"status": "CLOSED", "evidence": {"day": "2026-09-25"}}})
    valid, invalid = validate_reconciliation(data)
    assert list(valid) == [closed_id]
    assert invalid == {"a": "MALFORMED_OR_EMPTY", "b": "MALFORMED_OR_EMPTY", "c": "MISSING_STATUS",
                       "d": "UNSUPPORTED_STATUS", "e": "MISSING_EVIDENCE", "f": "MISSING_EVIDENCE",
                       "g": "EVIDENCE_NOT_IN_JOURNAL"}
    (data / "position_reconciliation.json").write_text("{not json", encoding="utf-8")
    assert validate_reconciliation(data) == ({}, {"*": "UNREADABLE_RECONCILIATION_FILE"})


def test_closed_record_contradicted_by_a_later_open_is_rejected(tmp_path, monkeypatch):
    commit = session_with_exit(tmp_path, monkeypatch, notice="sent")
    as_earlier_day(tmp_path, "2026-09-25")
    reopened = replace(open_position_of(tmp_path, "2026-09-25"), is_open=True)
    journal_row(tmp_path, "2026-09-26", reopened)                # a later journal disagrees
    reconciliation(tmp_path, {commit["position_id"]: {"status": "CLOSED", "evidence": {"day": "2026-09-25"}}})
    data = tmp_path / "data"
    assert validate_reconciliation(data)[1] == {commit["position_id"]: "CONTRADICTED_BY_LATER_OPEN"}
    assert prior_open_positions(data, __import__("datetime").date(2026, 9, 28)) == [
        f"2026-09-26:{commit['position_id']}"]


# ------------------------------------- restored position: monitored, stop, close
def test_restored_prior_day_position_is_verified_monitored_and_closed_durably(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    env = build(tmp_path, 60, monkeypatch)
    try:
        assert env.safety.status()["restored_prior_position"] == f"2026-09-25:{position_id}"
        position = env.runner.engine.position
        assert "RESTORED_POSITION_MONITORING_UNVERIFIED" in env.safety.entry_blocks(
            env.runner.engine.build_snapshot(env.inputs))                # unverified until fresh quotes
        fresh_quotes(env, position)
        env.runner.engine.last_snapshot = env.runner.engine.build_snapshot(env.inputs)
        eventually(lambda: env.safety.status()["monitoring"] == "VERIFIED", timeout=5)
        before = env.safety.stop_evaluations
        eventually(lambda: env.safety.stop_evaluations >= before + 3)   # stops evaluated on fresh quotes
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in startup_blocks(env)    # entries stay closed meanwhile
        fresh_quotes(env, position, spot=position.plan.stop - 10, premium=1)
        eventually(lambda: env.runner.engine.position is None or not env.runner.engine.position.is_open, timeout=5)
        eventually(lambda: not env.runner.journal.unresolved(), timeout=5)
    finally:
        close(env, monkeypatch)
    env = build(tmp_path, 120, monkeypatch)                      # the durable CLOSE ends the block
    try:
        assert "PRIOR_DAY_POSITION_UNRESOLVED" not in startup_blocks(env)
        assert env.safety.status()["restored_prior_position"] is None
    finally:
        close(env, monkeypatch)


def test_repeated_restarts_keep_an_unclosed_prior_position_blocked_and_monitored(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    for offset in (60, 2 * DAY, 9 * DAY):
        env = build(tmp_path, offset, monkeypatch)
        try:
            assert "PRIOR_DAY_POSITION_UNRESOLVED" in startup_blocks(env), offset
            assert env.runner.engine.position.position_id == position_id
        finally:
            close(env, monkeypatch)
