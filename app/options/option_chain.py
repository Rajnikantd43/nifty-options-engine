"""Parse and fetch the Upstox put/call option chain.

Response shape per the official documentation (`GET /v2/option/chain`):

    data[] = { expiry, pcr, strike_price, underlying_key, underlying_spot_price,
               call_options: { instrument_key, market_data{...}, option_greeks{...} },
               put_options:  { same } }

Fields the broker omits stay `None`. Nothing is defaulted to zero, because a
missing IV, OI or bid is a reason to stand aside, not a reason to compute with
a fabricated value.
"""

from typing import Any, Iterable, Sequence

from app.broker.upstox import UpstoxClient
from app.config.settings import Settings
from app.market_data.models import (
    OptionChainSnapshot, OptionLeg, OptionStrike, OptionType,
)
from app.utils.logging import get_logger
from app.utils.time_utils import now_ist

LOGGER = get_logger("chain")


def _number(value: Any) -> float | None:
    """Finite numbers only; anything else is absent."""
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        return None
    result = float(value)
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _positive(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and result > 0 else None


def _non_negative(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and result >= 0 else None


def _count(value: Any) -> int | None:
    result = _non_negative(value)
    return None if result is None else int(result)


def parse_leg(payload: Any, option_type: OptionType) -> OptionLeg | None:
    """Build one CE or PE leg from a `call_options` / `put_options` object."""
    if not isinstance(payload, dict):
        return None
    key = payload.get("instrument_key")
    if not isinstance(key, str) or not key:
        return None

    market = payload.get("market_data")
    market = market if isinstance(market, dict) else {}
    greeks = payload.get("option_greeks")
    greeks = greeks if isinstance(greeks, dict) else {}

    return OptionLeg(
        instrument_key=key,
        option_type=option_type,
        last_price=_positive(market.get("ltp")),
        close_price=_positive(market.get("close_price")),
        open_interest=_non_negative(market.get("oi")),
        previous_open_interest=_non_negative(market.get("prev_oi")),
        volume=_count(market.get("volume")),
        bid_price=_positive(market.get("bid_price")),
        ask_price=_positive(market.get("ask_price")),
        bid_qty=_count(market.get("bid_qty")),
        ask_qty=_count(market.get("ask_qty")),
        implied_volatility=_positive(greeks.get("iv")),
        delta=_number(greeks.get("delta")),
        gamma=_number(greeks.get("gamma")),
        theta=_number(greeks.get("theta")),
        vega=_number(greeks.get("vega")),
        probability_of_profit=_number(greeks.get("pop")),
    )


def parse_chain(rows: Iterable[dict[str, Any]], underlying_key: str,
                expiry: str, fetched_at=None) -> OptionChainSnapshot:
    """Convert broker rows into an immutable chain snapshot."""
    strikes: list[OptionStrike] = []
    spot: float | None = None

    for row in rows:
        strike = _positive(row.get("strike_price"))
        if strike is None:
            continue
        if spot is None:
            spot = _positive(row.get("underlying_spot_price"))
        strikes.append(OptionStrike(
            strike=strike,
            expiry=str(row.get("expiry") or expiry),
            call=parse_leg(row.get("call_options"), OptionType.CE),
            put=parse_leg(row.get("put_options"), OptionType.PE),
            broker_pcr=_number(row.get("pcr")),
        ))

    strikes.sort(key=lambda item: item.strike)
    return OptionChainSnapshot(
        underlying_key=underlying_key,
        expiry=expiry,
        fetched_at=fetched_at if fetched_at is not None else now_ist(),
        spot=spot,
        strikes=tuple(strikes),
    )


def restrict_to_window(chain: OptionChainSnapshot, strikes: Sequence[float],
                       tolerance: float = 1e-6) -> OptionChainSnapshot:
    """Keep only the monitored strikes, so stored rows stay compact."""
    wanted = list(strikes)
    kept = tuple(
        item for item in chain.strikes
        if any(abs(item.strike - target) <= tolerance for target in wanted)
    )
    return OptionChainSnapshot(
        underlying_key=chain.underlying_key, expiry=chain.expiry,
        fetched_at=chain.fetched_at, spot=chain.spot, strikes=kept,
    )


class OptionChainService:
    """Fetches the chain for the active expiry, honouring a refresh budget."""

    def __init__(self, settings: Settings, client: UpstoxClient) -> None:
        self.settings = settings
        self.client = client
        self._failures = 0

    @property
    def consecutive_failures(self) -> int:
        return self._failures

    def fetch(self, expiry: str) -> OptionChainSnapshot:
        """Fetch and parse the chain. Raises `BrokerError` on failure."""
        underlying = self.settings.instruments.underlying_key
        rows = self.client.option_chain(underlying, expiry)
        snapshot = parse_chain(rows, underlying, expiry)
        if not snapshot.strikes:
            self._failures += 1
            LOGGER.warning("Option chain for %s returned no usable strikes", expiry)
        else:
            self._failures = 0
        return snapshot

    def fetch_window(self, expiry: str, spot: float, step: int) -> OptionChainSnapshot:
        """Fetch the chain, then trim it to the configured ATM neighbourhood."""
        from app.options.contracts import strike_window

        full = self.fetch(expiry)
        window = strike_window(spot, step, self.settings.instruments.atm_strikes_each_side)
        return restrict_to_window(full, window)
