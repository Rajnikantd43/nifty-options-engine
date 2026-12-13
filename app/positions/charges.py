"""Transaction charges for long NIFTY option orders.

A paper result that ignores costs flatters every small winner. Each simulated
order pays, on its premium turnover:

* brokerage: a flat amount per executed order,
* STT: on the sell side only,
* exchange transaction charge and SEBI turnover fee: both sides,
* stamp duty: on the buy side only,
* GST: on brokerage plus exchange and SEBI charges.

Rates are configuration, not constants, because budgets and exchange circulars
change them. Exercise and assignment are not modelled: every paper position is
closed before the mandatory exit, never held to settlement.
"""

from app.config.settings import Settings

BUY = "BUY"
SELL = "SELL"


def order_charges(premium: float | None, units: int, side: str,
                  settings: Settings) -> float:
    """All charges for one order of `units` at `premium`. Zero when disabled."""
    risk = settings.risk
    if not risk.charges_enabled or premium is None or premium <= 0 or units <= 0:
        return 0.0
    turnover = premium * units
    brokerage = risk.brokerage_per_order
    exchange = turnover * risk.exchange_txn_percent / 100.0
    sebi = turnover * risk.sebi_fee_percent / 100.0
    gst = (brokerage + exchange + sebi) * risk.gst_percent / 100.0
    if side == SELL:
        tax = turnover * risk.stt_sell_percent / 100.0
    elif side == BUY:
        tax = turnover * risk.stamp_duty_buy_percent / 100.0
    else:
        raise ValueError(f"Unknown order side: {side}")
    return brokerage + exchange + sebi + gst + tax


def round_trip_charges(entry_premium: float, exit_premium: float, units: int,
                       settings: Settings) -> float:
    """Buy then sell the same units in one order each."""
    return (order_charges(entry_premium, units, BUY, settings)
            + order_charges(exit_premium, units, SELL, settings))
