"""Entry checks on the option itself rather than on the chart.

Two things an option buyer can be right about NIFTY and still lose on:

* **Premium confirmation.** If NIFTY moved in the trade's favour since the last
  cycle but the chosen option barely moved, something is absorbing the move:
  option sellers leaning on that strike, or implied volatility draining out of
  the premium. Delta says roughly how much the option *should* have moved;
  a premium that delivered well under that is refusing to confirm.

* **IV rank.** India VIX is NIFTY's 30-day implied volatility. When it sits
  near the top of its own one-year range, options are expensive and tend to
  cheapen as volatility reverts, which a long option pays for even when the
  direction is right.

Both return a reason to block, or None. Missing data never blocks here and is
never filled in: no previous quote, no delta, or too little VIX history simply
means the check has nothing to say.
"""

from typing import Sequence

from app.config.settings import Settings
from app.market_data.models import (
    ContractChoice, Direction, OptionChainSnapshot, OptionLeg, VolatilitySnapshot,
)


def _mid(bid: float | None, ask: float | None, last: float | None) -> float | None:
    if bid is not None and ask is not None and bid > 0 and ask >= bid:
        return (bid + ask) / 2.0
    return last if last is not None and last > 0 else None


def _leg(chain: OptionChainSnapshot, instrument_key: str) -> OptionLeg | None:
    for strike in chain.strikes:
        for leg in (strike.call, strike.put):
            if leg is not None and leg.instrument_key == instrument_key:
                return leg
    return None


def premium_confirmation(contract: ContractChoice, direction: Direction,
                         previous: OptionChainSnapshot | None,
                         current: OptionChainSnapshot | None,
                         atr: float | None, settings: Settings) -> str | None:
    """Block when the option lagged a favourable underlying move."""
    strategy = settings.strategy
    if strategy.premium_confirm_min_ratio <= 0 or previous is None or current is None:
        return None
    if atr is None or atr <= 0 or previous.spot is None or current.spot is None:
        return None
    elapsed = (current.fetched_at - previous.fetched_at).total_seconds()
    if not 60 <= elapsed <= 15 * 60:
        return None     # same read, or too far apart to compare like for like
    then = _leg(previous, contract.instrument_key)
    if then is None:
        return None
    before = _mid(then.bid_price, then.ask_price, then.last_price)
    now = _mid(contract.bid_price, contract.ask_price, contract.last_price)
    deltas = [abs(value) for value in (then.delta, contract.delta) if value is not None]
    if before is None or now is None or not deltas:
        return None

    move = current.spot - previous.spot
    favourable = move if direction is Direction.CALL else -move
    if favourable < atr * strategy.premium_confirm_min_move_atr:
        return None     # no meaningful favourable move: nothing to confirm
    expected = favourable * (sum(deltas) / len(deltas))
    gained = now - before
    if gained >= expected * strategy.premium_confirm_min_ratio:
        return None
    return (f"premium not confirming: NIFTY moved {favourable:.0f} points in favour "
            f"over {elapsed / 60:.0f} min but {contract.trading_symbol} changed "
            f"{gained:+.1f} against about {expected:+.1f} implied by delta")


def vix_percentile(current: float | None,
                   closes: Sequence[float]) -> tuple[float | None, int]:
    """Share of `closes` strictly below `current`, 0-100, and the sample size."""
    usable = [value for value in closes if value is not None and value > 0]
    if current is None or current <= 0 or not usable:
        return None, len(usable)
    below = sum(1 for value in usable if value < current)
    return below / len(usable) * 100.0, len(usable)


def iv_rank_block(volatility: VolatilitySnapshot, settings: Settings) -> str | None:
    """Block buying premium while implied volatility is historically rich."""
    strategy = settings.strategy
    rank = volatility.vix_percentile
    if (strategy.iv_rank_max_percentile <= 0 or rank is None
            or volatility.vix_history_days < strategy.iv_rank_min_history_days):
        return None
    if rank < strategy.iv_rank_max_percentile:
        return None
    return (f"options are expensive: India VIX {volatility.vix:.2f} is above "
            f"{rank:.0f}% of the last {volatility.vix_history_days} daily closes "
            f"(limit {strategy.iv_rank_max_percentile:.0f}); a long option risks "
            f"losing value as volatility falls back")
