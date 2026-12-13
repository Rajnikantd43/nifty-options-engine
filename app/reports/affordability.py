"""What ATM CALL / PUT lots the account balance can support. Information only.

Computes, for the ATM strike of the expiry the engine would use:
* cost of one lot at the ask (what a buyer actually pays),
* lots the available funds can pay for,
* lots allowed by the per-trade risk budget, two ways:
    - full premium at risk (a bought option can expire worthless), and
    - with a stop at STOP_FRACTION of premium (about what the engine used today),
* the binding (smallest) number.
It places no order, approves nothing and changes no setting.
"""

import math
from dataclasses import dataclass

STOP_FRACTION = 0.20      # engine trade 2026-10-12: entry 89.05, stop 70.81 (~20%)


@dataclass(frozen=True)
class SideAffordability:
    side: str
    strike: float
    instrument_key: str
    ask: float | None
    ltp: float | None
    cost_per_lot: float | None
    lots_by_funds: int | None
    lots_by_risk_full_premium: int | None
    lots_by_risk_with_stop: int | None
    binding_lots: int | None
    note: str


def atm_strike(chain):
    if chain.spot is None or not chain.strikes:
        return None
    return min(chain.strikes, key=lambda s: abs(s.strike - chain.spot))


def side_affordability(side, row, available, risk_budget, lot_size, stop_fraction=STOP_FRACTION):
    leg = row.call if side == "CALL" else row.put
    if leg is None:
        return SideAffordability(side, row.strike, "", None, None, None, None, None, None, None,
                                 "no quote for this leg")
    price = leg.ask_price or leg.last_price
    note = "priced at ask" if leg.ask_price else "no ask quoted: priced at last trade (market closed?)"
    if price is None or available is None:
        return SideAffordability(side, row.strike, leg.instrument_key, leg.ask_price, leg.last_price,
                                 None, None, None, None, None, "price or funds unavailable")
    cost = price * lot_size
    by_funds = math.floor(available / cost)
    by_full = math.floor(risk_budget / cost)
    by_stop = math.floor(risk_budget / (cost * stop_fraction))
    binding = min(by_funds, by_stop)
    if by_full == 0:
        note += "; even 1 lot risks more than the per-trade budget if the option expires worthless"
    return SideAffordability(side, row.strike, leg.instrument_key, leg.ask_price, leg.last_price,
                             round(cost, 2), by_funds, by_full, by_stop, binding, note)


def compute(chain, available, risk_percent, lot_size, stop_fraction=STOP_FRACTION):
    row = atm_strike(chain)
    if row is None:
        return None, []
    risk_budget = (available or 0) * risk_percent / 100.0
    sides = [side_affordability(s, row, available, risk_budget, lot_size, stop_fraction)
             for s in ("CALL", "PUT")]
    return {"spot": chain.spot, "expiry": chain.expiry, "atm_strike": row.strike,
            "available_funds": available, "risk_percent": risk_percent,
            "risk_budget": round(risk_budget, 2), "lot_size": lot_size,
            "stop_fraction": stop_fraction}, sides
