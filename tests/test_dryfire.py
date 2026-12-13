"""Dry-fire order layer: describes and checks real orders, never sends them. Fixtures only."""

import re
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

import pytest

from app.config.settings import Settings
from app.execution import dryfire as df
from app.utils.time_utils import IST

ROOT = Path(__file__).resolve().parents[1]


def ist(h, m, s=0):
    return datetime(2026, 10, 12, h, m, s, tzinfo=IST)


def ctx(funds=500_000.0, **kw):
    base = dict(funds_available=funds, risk_percent=1.0, daily_loss_percent=3.0, lot_size=65,
                max_trades_per_day=4, entry_cutoff=dtime(14, 45))
    base.update(kw)
    return df.Context(**base)


KEY = "NSE_FO|1"


def quotes(*points):
    rows = []
    for (h, m, s), bid, ask in points:
        rows.append({"timestamp": ist(h, m, s).isoformat(), "pe_instrument_key": KEY,
                     "pe_bid": bid, "pe_ask": ask, "pe_ltp": (bid + ask) / 2})
    return df.Quotes(rows)


def trade(opened=(10, 30, 2), closed=(10, 40, 2), status="CLOSED", qty=65, exit_premium=80.0):
    base = {"position_id": "P1", "trading_symbol": "NIFTY 22450 PE", "instrument_key": KEY,
            "opened_at": ist(*opened).isoformat(), "quantity": str(qty), "entry_premium": "89.05",
            "stop_premium": "70.81", "status": "OPEN", "closed_at": "", "exit_premium": "", "total_pnl": "0"}
    rows = [base]
    if status == "CLOSED":
        rows.append(dict(base, status="CLOSED", closed_at=ist(*closed).isoformat(),
                         exit_premium=str(exit_premium), total_pnl="-650"))
    return rows


QUOTES = quotes(((10, 30, 0), 88.9, 89.05), ((10, 31, 0), 89.5, 89.7), ((10, 40, 0), 79.8, 80.0),
                ((10, 41, 0), 79.0, 79.2))


def by_purpose(intents):
    return {i.purpose: i for i in intents}


# ------------------------------------------------------------- never sends

def test_send_is_structurally_impossible():
    assert df.SEND_ENABLED is False
    sources = list((ROOT / "app" / "execution").rglob("*.py")) + [ROOT / "scripts" / "dryfire_session.py"]
    # Split words so test_safety's own scan of test files does not flag this pattern.
    forbidden = re.compile("|".join(["place_order", "modify_order", "/order/", r"requests\.post", r"\.post\(",
                                     "url" + "open", r"socket\."]))
    offenders = [p.name for p in sources if forbidden.search(p.read_text(encoding="utf-8"))]
    assert offenders == []
    from app.broker.upstox import UpstoxClient
    assert not [n for n in dir(UpstoxClient) if "order" in n.lower() and "charges" not in n.lower()]


def test_live_trading_setting_still_refused():
    from app.config.settings import ConfigurationError
    with pytest.raises(ConfigurationError):
        Settings(enable_live_trading=True)


# ------------------------------------------------------------- pre-trade checks

def test_small_real_balance_is_rejected_but_still_simulated():
    entry = by_purpose(df.build_intents(trade(), QUOTES, ctx(funds=7993.08), Settings()))["ENTRY"]
    failed = {c["name"] for c in entry.checks if not c["passed"]}
    assert entry.verdict == "WOULD_REJECT" and "RISK_PER_TRADE" in failed
    assert entry.real_affordable_lots == 0
    assert entry.sim_status == "FILLED" and entry.sim_fill_price == 89.05   # plumbing still measured


def test_adequate_balance_would_send_with_marketable_limit():
    intents = by_purpose(df.build_intents(trade(), QUOTES, ctx(), Settings()))
    entry = intents["ENTRY"]
    assert entry.verdict == "WOULD_SEND" and entry.limit_price == df.round_tick(89.05 * 1.01, up=True)
    assert entry.side == "BUY" and entry.order_type == "LIMIT" and entry.product == "I"
    stop = intents["PROTECTIVE_STOP"]
    assert stop.order_type == "SL" and stop.trigger_price == 70.8 and stop.limit_price < stop.trigger_price
    assert intents["EXIT"].side == "SELL" and intents["CANCEL_STOP"].sim_status == "STOP_NOT_TRIGGERED"


@pytest.mark.parametrize("kwargs,check", [
    ({"kill_switch": True}, "KILL_SWITCH"),
    ({"funds": None}, "FUNDS"),
    ({"trades_today": 4}, "MAX_TRADES"),
    ({"realised_today": -20_000.0}, "DAILY_LOSS"),
])
def test_each_gate_rejects_entries(kwargs, check):
    funds = kwargs.pop("funds", 500_000.0)
    entry = by_purpose(df.build_intents(trade(), QUOTES, ctx(funds=funds, **kwargs), Settings()))["ENTRY"]
    assert entry.verdict == "WOULD_REJECT" and check in {c["name"] for c in entry.checks if not c["passed"]}


def test_entry_after_cutoff_is_rejected():
    rows = trade(opened=(14, 50, 0), closed=(15, 0, 0))
    q = quotes(((14, 50, 0), 50.0, 50.2))
    entry = by_purpose(df.build_intents(rows, q, ctx(), Settings()))["ENTRY"]
    assert "ENTRY_CUTOFF" in {c["name"] for c in entry.checks if not c["passed"]}


def test_exits_and_stops_are_never_blocked_even_with_kill_switch():
    intents = by_purpose(df.build_intents(trade(), QUOTES, ctx(kill_switch=True), Settings()))
    for purpose in ("PROTECTIVE_STOP", "CANCEL_STOP", "EXIT"):
        assert intents[purpose].verdict == "WOULD_SEND"


def test_stale_exit_quote_prices_from_the_paper_exit():
    q = quotes(((10, 30, 0), 88.9, 89.05), ((10, 35, 0), 99.0, 99.2))      # nothing near the 10:40 exit
    exit_ = by_purpose(df.build_intents(trade(exit_premium=80.0), q, ctx(), Settings()))["EXIT"]
    assert exit_.limit_price == df.round_tick(80.0 * 0.98, up=False)
    assert "QUOTE_FRESH" in {c["name"] for c in exit_.checks if not c["passed"]}


def test_stop_simulation_triggers_on_a_bid_through_the_trigger():
    q = quotes(((10, 30, 0), 88.9, 89.05), ((10, 35, 0), 70.0, 70.3), ((10, 40, 0), 69.0, 69.5))
    cancel = by_purpose(df.build_intents(trade(), q, ctx(), Settings()))["CANCEL_STOP"]
    assert cancel.sim_status == "STOP_TRIGGERED_FILLED" and cancel.sim_fill_price == 70.0


# ------------------------------------------------------------- ledger and timing

def test_ledger_is_append_only_and_idempotent(tmp_path):
    path = tmp_path / "dryfire_orders.csv"
    intents = df.build_intents(trade(), QUOTES, ctx(), Settings())
    assert df.append_new(path, intents) == 4
    again = df.build_intents(trade(), QUOTES, ctx(), Settings())
    assert [i.intent_id for i in again] == [i.intent_id for i in intents]   # deterministic ids
    assert df.append_new(path, again) == 0
    rows = df.read_csv(path)
    assert len(rows) == 4 and {r["send_enabled"] for r in rows} == {"False"}


def test_live_mode_waits_for_the_fill_window():
    rows = trade()
    early = df.build_intents(rows, QUOTES, ctx(), Settings(), as_of=ist(10, 31))
    assert early == []                                                     # entry not judged yet
    mid = df.build_intents(rows, QUOTES, ctx(), Settings(), as_of=ist(10, 41))
    assert [i.purpose for i in mid] == ["ENTRY", "PROTECTIVE_STOP"]        # exit not judged yet
    late = df.build_intents(rows, QUOTES, ctx(), Settings(), as_of=ist(10, 45))
    assert [i.purpose for i in late] == ["ENTRY", "PROTECTIVE_STOP", "CANCEL_STOP", "EXIT"]


def test_round_tick():
    assert df.round_tick(89.951, up=True) == 90.0 and df.round_tick(89.951, up=False) == 89.95
    assert df.round_tick(70.8, up=False) == 70.8
