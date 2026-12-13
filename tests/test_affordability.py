"""Affordability arithmetic (information only). Fixture chain; no network."""

from datetime import datetime

from app.market_data.models import OptionChainSnapshot, OptionLeg, OptionStrike, OptionType
from app.reports.affordability import compute


def leg(kind, ask, ltp):
    return OptionLeg(instrument_key=f"NSE_FO|{kind}", option_type=kind, last_price=ltp, ask_price=ask)


def chain(spot):
    strikes = tuple(OptionStrike(strike=s, expiry="2026-10-19",
                                 call=leg(OptionType.CE, 70.0, 69.0), put=leg(OptionType.PE, 80.0, 79.0))
                    for s in (22300.0, 22350.0, 22400.0))
    return OptionChainSnapshot(underlying_key="NSE_INDEX|Nifty 50", expiry="2026-10-19",
                               fetched_at=datetime(2026, 10, 12, 15, 30), spot=spot, strikes=strikes)


def test_small_account_cannot_meet_its_own_risk_rule():
    info, (call, put) = compute(chain(22363.0), available=8000.0, risk_percent=1.0, lot_size=65)
    assert info["atm_strike"] == 22350.0 and info["risk_budget"] == 80.0
    assert call.cost_per_lot == 4550.0 and call.lots_by_funds == 1
    assert call.lots_by_risk_with_stop == 0 and call.binding_lots == 0
    assert "risks more than the per-trade budget" in call.note


def test_larger_account_is_limited_by_the_tighter_of_cash_and_risk():
    _, (call, _) = compute(chain(22363.0), available=500_000.0, risk_percent=1.0, lot_size=65)
    # risk budget 5,000; 20% stop on a 4,550 lot = 910 -> 5 lots; cash allows 109
    assert call.lots_by_risk_with_stop == 5 and call.binding_lots == 5
