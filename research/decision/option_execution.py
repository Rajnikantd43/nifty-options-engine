"""Is a long NIFTY option executable, and what move must the index make to pay for it?

Uses the broker's recorded quote (bid/ask/greeks) from the engine's chain snapshot.
Fails closed: missing, stale, future-dated, crossed, zero-bid or over-wide quotes
are not executable, and missing greeks make the hurdle UNKNOWN rather than guessed.

The hurdle is FIRST-ORDER and MODELED: round-trip cost per unit (pay the ask, receive
the bid at the same spread, statutory charges, theta over the holding time) divided
by |delta|. Gamma, IV change and a widening spread are ignored and stated as such.
Theta is the broker's per-day figure, prorated over a 375-minute session.
"""

from dataclasses import asdict, dataclass
from datetime import datetime

from app.positions.charges import BUY, SELL, order_charges

SESSION_MINUTES = 375
EXECUTABLE = "EXECUTABLE"


@dataclass(frozen=True)
class QuoteCheck:
    status: str                      # EXECUTABLE | NO_QUOTE | FUTURE_QUOTE | STALE | INVALID | WIDE_SPREAD
    quote_age_seconds: float | None
    bid: float | None
    ask: float | None
    spread: float | None
    spread_percent: float | None     # of mid
    delta: float | None
    theta: float | None
    gamma: float | None
    vega: float | None
    iv: float | None
    evidence: str = "LIVE_BROKER_QUOTE"

    def to_dict(self):
        return asdict(self)


def check_quote(leg, fetched_at: datetime, as_of: datetime, max_age_seconds: float,
                max_spread_percent: float) -> QuoteCheck:
    """Executable-quote verdict for one option leg observed at `fetched_at`."""
    if leg is None or fetched_at is None:
        return QuoteCheck("NO_QUOTE", None, None, None, None, None, None, None, None, None, None)
    age = (as_of - fetched_at).total_seconds()
    bid, ask = leg.bid_price, leg.ask_price
    greeks = dict(delta=leg.delta, theta=leg.theta, gamma=leg.gamma, vega=leg.vega, iv=leg.implied_volatility)
    valid = bid is not None and ask is not None and bid > 0 and ask > 0 and ask >= bid
    spread = (ask - bid) if valid else None
    pct = spread / ((ask + bid) / 2) * 100 if valid else None
    if age < 0:
        status = "FUTURE_QUOTE"
    elif age > max_age_seconds:
        status = "STALE"
    elif not valid:
        status = "INVALID"
    elif pct > max_spread_percent:
        status = "WIDE_SPREAD"
    else:
        status = EXECUTABLE
    return QuoteCheck(status, age, bid, ask, spread, pct, **greeks)


@dataclass(frozen=True)
class Hurdle:
    status: str                        # OK | UNKNOWN
    horizon_minutes: int
    cost_per_unit: float | None        # premium the position must gain to break even
    spread_per_unit: float | None
    charges_per_unit: float | None
    theta_per_unit: float | None
    underlying_points: float | None    # first-order index move needed (cost / |delta|)
    reason: str | None = None
    label: str = "MODELED_FIRST_ORDER"

    def to_dict(self):
        return asdict(self)


def buy_hurdle(quote: QuoteCheck, lot_size: int, horizon_minutes: int, settings) -> Hurdle:
    """Break-even for buying one lot at the ask and selling at the bid after `horizon_minutes`."""
    if quote.status != EXECUTABLE:
        return Hurdle("UNKNOWN", horizon_minutes, None, None, None, None, None, f"quote {quote.status}")
    charges = (order_charges(quote.ask, lot_size, BUY, settings)
               + order_charges(quote.bid, lot_size, SELL, settings)) / lot_size
    spread = quote.spread
    if quote.theta is None or quote.delta is None or abs(quote.delta) < 1e-6:
        cost = spread + charges
        return Hurdle("UNKNOWN", horizon_minutes, cost, spread, charges, None, None, "missing greeks")
    theta = abs(quote.theta) * horizon_minutes / SESSION_MINUTES
    cost = spread + charges + theta
    return Hurdle("OK", horizon_minutes, cost, spread, charges, theta, cost / abs(quote.delta))


def modeled_backtest_spread(premium: float) -> float:
    """Full spread implied by the historical option simulator (research/option_sim.half)."""
    return 2 * max(0.05, premium * 0.0025)
