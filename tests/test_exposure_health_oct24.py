"""24 Oct: exposure-derived monitoring health (Codex review of engine-rc-2026-10-23.7).
Synthetic fixtures only; no network, email or broker.

Codex's reproduction was not available in this workspace; the reported state is
reproduced independently: a trade-ledger OPEN position whose position journal is
missing blocked entries, yet the risk monitor reported healthy=true, FLAT and no
stop evaluations. On rc-.7 `healthy` is True here; it must be False/UNRESOLVED.
"""
from datetime import datetime, timedelta

import pytest

from app.market_data.models import Tick
from app.reports.early_alerts import engine_health_check
from app.utils.time_utils import IST
from tests.hardkill_child import build
from tests.test_cross_day_exit_recovery_oct24 import as_earlier_day, close
from tests.test_oct21_incident_safety import eventually
from tests.test_position_reconciliation_oct24 import header_only, reconciliation, session_left_open

DAY = 86400


def responsive(env):
    eventually(lambda: env.safety.status()["checks"] >= 3, timeout=5)


def lost_journal(root, how):
    path = root / "data" / "2026-09-25" / "position_state.csv"
    if how == "missing":
        path.unlink()
    else:
        header_only(root, "2026-09-25")


def watcher_alerts(env):
    """What the watcher derives from the persisted runtime status (same payload)."""
    now = datetime(2026, 10, 26, 11, 0, tzinfo=IST)
    status = {"timestamp": now.isoformat(), "running": True, "position_monitor": env.safety.status(),
              "paper_position_open": env.runner._paper_position_open()}
    streak = {}
    engine_health_check(status, now, streak)
    return engine_health_check(status, now, streak)


# --------------------------------------------------------------- reproduction
@pytest.mark.parametrize("how", ["missing", "header-only"])
def test_open_ledger_position_without_journal_is_unresolved_and_unhealthy(tmp_path, monkeypatch, how):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    lost_journal(tmp_path, how)
    env = build(tmp_path, 60, monkeypatch)
    try:
        responsive(env)
        status = env.safety.status()
        assert status["healthy"] is False and status["monitoring"] == "UNRESOLVED"
        exposure = status["exposure"]
        assert exposure["state"] == "UNRESOLVED" and exposure["cause"] == "LEDGER_OPEN_POSITION_UNVERIFIED"
        assert exposure["positions"] == [f"2026-09-25:{position_id}"]
        assert exposure["stop_evaluations"] == 0 and exposure["last_stop_evaluation_at"] is None
        assert status["reason"] == "LEDGER_OPEN_POSITION_UNVERIFIED"
        # Propagation: runtime status, watcher and dashboard agree.
        assert env.runner._paper_position_open() is None                # unknown, never "flat"
        (alert,) = [a for a in watcher_alerts(env) if a["key"] == "ops:position_monitor"]
        assert "Exposure UNRESOLVED" in alert["body"] and position_id in alert["body"]
        import scripts.agent_dashboard as dash
        from app.config.settings import load_settings
        graph = dash.lineage(load_settings(), {"session": {"state": "ONLINE", "position_monitor": status},
                                               "agents": []}, {"collector": {"state": "CLOSED"}, "sources": []})
        assert {n["id"]: n for n in graph["trading"]["nodes"]}["position_risk"]["state"] == "UNRESOLVED"
        assert "LEDGER_OPEN_POSITION_UNVERIFIED" in env.safety.entry_blocks(env.runner.engine.build_snapshot(env.inputs))
    finally:
        close(env, monkeypatch)


def test_unresolved_exposure_survives_restarts_ack_and_invalid_reconciliation(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")
    lost_journal(tmp_path, "header-only")
    records = [None, {"exit_notice_days_acknowledged": ["2026-09-25"]},
               {"exit_notice_days_acknowledged": ["2026-09-25"], position_id: {"status": "OPEN", "resolution": None}}]
    for n, record in enumerate(records):
        if record is not None:
            reconciliation(tmp_path, record)
        env = build(tmp_path, 60 + n * DAY, monkeypatch)
        try:
            responsive(env)
            status = env.safety.status()
            assert status["healthy"] is False and status["exposure"]["state"] == "UNRESOLVED", record
        finally:
            close(env, monkeypatch)


# --------------------------------------------- restored OPEN: no, stale, fresh
def test_restored_position_health_follows_quote_quality(tmp_path, monkeypatch):
    position_id = session_left_open(tmp_path, monkeypatch)
    as_earlier_day(tmp_path, "2026-09-25")                       # journal verifies the OPEN position
    env = build(tmp_path, 60, monkeypatch)
    try:
        runner, position = env.runner, env.runner.engine.position
        assert position.position_id == position_id
        responsive(env)
        status = env.safety.status()                             # no quote for the contract yet
        assert status["exposure"]["state"] == "OPEN_UNVERIFIED" and status["healthy"] is False
        assert env.runner._paper_position_open() is True
        stale = env.now[0] - timedelta(seconds=120)              # stale quotes: still unverified
        runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, stale, position.entry_spot))
        runner.state.on_tick(Tick(position.contract.instrument_key, stale, position.entry_premium,
                                  bid_price=position.entry_premium))
        runner.engine.last_snapshot = runner.engine.build_snapshot(env.inputs)
        before = env.safety.stop_evaluations
        responsive(env)
        status = env.safety.status()
        assert status["exposure"]["state"] == "OPEN_UNVERIFIED" and status["healthy"] is False
        assert env.safety.stop_evaluations == before               # no stop evaluated on stale data
        runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, env.now[0], position.entry_spot))
        runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], position.entry_premium,
                                  bid_price=position.entry_premium))
        eventually(lambda: env.safety.status()["exposure"]["state"] == "OPEN_MONITORED", timeout=5)
        status = env.safety.status()
        assert status["healthy"] is True and status["exposure"]["last_stop_evaluation_at"] is not None
        assert "PRIOR_DAY_POSITION_UNRESOLVED" in status["startup_blocks"]   # entries stay closed
    finally:
        close(env, monkeypatch)


def test_normal_flat_session_is_unchanged(tmp_path, monkeypatch):
    env = build(tmp_path, 1, monkeypatch)
    try:
        eventually(lambda: env.safety.status()["monitoring"] == "FLAT", timeout=5)
        status = env.safety.status()
        assert status["healthy"] is True and status["exposure"]["state"] == "FLAT"
        assert env.runner._paper_position_open() is False
        assert not [a for a in watcher_alerts(env) if a["key"] == "ops:position_monitor"]
    finally:
        close(env, monkeypatch)
