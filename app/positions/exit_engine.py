"""Exit decisions for an active paper position.

Priority order, enforced by the order of checks in `evaluate()`:

1. **Hard exits** — end-of-day/mandatory time, premium stop, underlying stop,
   trailing stop. These are marked `hard=True` and nothing may override them,
   including the AI layer.
2. **Soft exits** — structure invalidation, VWAP invalidation, momentum
   reversal, option-chain reversal, volatility event, time-based decay.
   Skipped for the first SOFT_EXIT_MIN_HOLD_MINUTES after entry unless the
   trade is already losing more than half its planned risk, so the first
   noisy bar cannot throw out a position that was just opened.
3. **Targets** — target 2 closes the position; target 1 takes a partial and
   arms the trail.
4. Otherwise HOLD.

The AI layer is deliberately not consulted here. It may add context to an exit
alert, but an LLM must never be in a position to talk the system out of a stop.
"""

from datetime import datetime, timedelta

from app.config.settings import Settings
from app.indicators import structure as structure_module
from app.market_data.models import (
    Direction, ExitAction, ExitDecision, ExitReason, MarketSnapshot,
    OIInterpretation, PaperPosition, VolatilityBand,
)
from app.positions import paper_position
from app.utils.logging import get_logger
from app.utils.time_utils import require_aware

LOGGER = get_logger("exits")

# A premium that has lost this fraction of its value is exited regardless of
# where the underlying is: option decay can outrun a spot-based stop.
_PREMIUM_STOP_FRACTION = 0.45
# Momentum reversal needs a real MACD flip, not a rounding wobble: the
# histogram must be against the position on two consecutive closed bars, and
# the latest reading must be at least this fraction of ATR. Previously the
# threshold was 0.0 on a single bar, so any wobble below zero exited the
# trade, which is how most paper trades were closed five minutes after entry.
_MACD_FLIP_ATR_FRACTION = 0.05
# Within the soft-exit grace period, a trade already losing more than this
# share of its planned premium risk may still be cut by a soft exit.
_EARLY_SOFT_EXIT_LOSS_SHARE = 0.5
# Sit through this many minutes of no progress before treating it as decay.
_STAGNATION_MINUTES = 45
_STAGNATION_ATR_FRACTION = 0.3


def _hard_exits(position: PaperPosition, snapshot: MarketSnapshot,
                premium: float | None, settings: Settings,
                now: datetime) -> ExitDecision | None:
    risk = settings.risk
    clock = require_aware(now).timetz().replace(tzinfo=None)

    if clock >= risk.mandatory_exit_time:
        return ExitDecision(
            ExitAction.EXIT, ExitReason.END_OF_DAY_EXIT,
            (f"mandatory exit time {risk.mandatory_exit_time:%H:%M} reached",),
            hard=True)

    if premium is not None and position.stop_premium is not None:
        if premium <= position.stop_premium:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.STOP_LOSS,
                (f"premium {premium:.2f} at or below the premium stop "
                 f"{position.stop_premium:.2f}",),
                hard=True)

    if premium is not None and position.entry_premium > 0:
        lost = 1.0 - premium / position.entry_premium
        if lost >= _PREMIUM_STOP_FRACTION:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.STOP_LOSS,
                (f"premium has lost {lost * 100:.0f}% of its value",),
                hard=True)

    stop = paper_position.effective_stop(position)
    trailing = position.trailing_stop
    spot = snapshot.spot
    breached = (spot <= stop) if position.direction is Direction.CALL else (spot >= stop)
    if breached:
        is_trailing = (trailing is not None and abs(stop - trailing) < 1e-9)
        reason = ExitReason.TRAILING_STOP if is_trailing else ExitReason.STOP_LOSS
        return ExitDecision(
            ExitAction.EXIT, reason,
            (f"spot {spot:.0f} breached the "
             f"{'trailing' if is_trailing else 'initial'} stop at {stop:.0f}",),
            hard=True)

    return None


def _target_exits(position: PaperPosition, snapshot: MarketSnapshot,
                  settings: Settings) -> ExitDecision | None:
    plan = position.plan
    spot = snapshot.spot

    if position.direction is Direction.CALL:
        hit_two = spot >= plan.target2
        hit_one = spot >= plan.target1
    else:
        hit_two = spot <= plan.target2
        hit_one = spot <= plan.target1

    if hit_two:
        return ExitDecision(
            ExitAction.EXIT, ExitReason.TARGET,
            (f"spot {spot:.0f} reached target 2 at {plan.target2:.0f}",))

    if hit_one and not position.partial_exit_done:
        return ExitDecision(
            ExitAction.PARTIAL_EXIT, ExitReason.TARGET,
            (f"spot {spot:.0f} reached target 1 at {plan.target1:.0f}",
             "banking half and trailing the remainder"),
            fraction=0.5)

    return None


def _histograms(snapshot: MarketSnapshot,
                settings: Settings) -> tuple[float | None, float | None]:
    """(previous, current) MACD histogram from the snapshot's closed candles.

    Both come from the same window so their comparison is consistent; only
    closed candles are used, so nothing after the decision time is seen.
    """
    from app.indicators.technical import macd

    strategy = settings.strategy
    closes = [c.close for c in snapshot.candles_5m if c.closed]
    if len(closes) < strategy.macd_slow + strategy.macd_signal + 1:
        return None, None
    _, _, current = macd(closes, strategy.macd_fast, strategy.macd_slow, strategy.macd_signal)
    _, _, previous = macd(closes[:-1], strategy.macd_fast, strategy.macd_slow,
                          strategy.macd_signal)
    return previous, current


def _previous_histogram(snapshot: MarketSnapshot, settings: Settings) -> float | None:
    previous, current = _histograms(snapshot, settings)
    # If the window disagrees in sign with the full-history value for the
    # current bar, it is too close to zero to call a reversal either way.
    full = snapshot.technical.macd_histogram
    if current is None or full is None or (current < 0) != (full < 0):
        return None
    return previous


def _in_soft_exit_grace(position: PaperPosition, premium: float | None,
                        settings: Settings, now: datetime) -> bool:
    """True while soft exits should be ignored for a freshly opened position."""
    hold = timedelta(minutes=settings.risk.soft_exit_min_hold_minutes)
    if require_aware(now) - position.opened_at >= hold:
        return False
    if premium is not None and position.stop_premium is not None:
        planned = position.entry_premium - position.stop_premium
        lost = position.entry_premium - premium
        if planned > 0 and lost >= planned * _EARLY_SOFT_EXIT_LOSS_SHARE:
            return False        # clearly failing: let soft exits cut it early
    return True


def _soft_exits(position: PaperPosition, snapshot: MarketSnapshot,
                settings: Settings, now: datetime) -> ExitDecision | None:
    technical = snapshot.technical
    metrics = snapshot.option_metrics
    spot = snapshot.spot
    atr = technical.atr
    bullish = position.direction is Direction.CALL

    # Structure invalidation: the thesis was a structure, and it has flipped.
    if bullish and structure_module.is_bearish(snapshot.structure.structure):
        return ExitDecision(
            ExitAction.EXIT, ExitReason.STRUCTURE_INVALIDATED,
            (f"structure turned {snapshot.structure.structure} against a long call",))
    if not bullish and structure_module.is_bullish(snapshot.structure.structure):
        return ExitDecision(
            ExitAction.EXIT, ExitReason.STRUCTURE_INVALIDATED,
            (f"structure turned {snapshot.structure.structure} against a long put",))

    failed = snapshot.structure.failed_breakout
    if settings.strategy.directional_fixes:
        # Only the failure that argues against this position: a failed breakdown is
        # good news for a call, and a failed upside breakout for a put.
        failed = (snapshot.structure.failed_breakout_up if bullish
                  else snapshot.structure.failed_breakout_down)
    if failed:
        return ExitDecision(
            ExitAction.EXIT, ExitReason.STRUCTURE_INVALIDATED,
            ("the breakout that justified the entry failed and price closed back inside",))

    # VWAP invalidation: a decisive close on the wrong side.
    if technical.vwap is not None and atr:
        offset = (spot - technical.vwap) / atr
        if bullish and offset < -0.4:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.VWAP_INVALIDATION,
                (f"closed {abs(offset):.2f} ATR below VWAP {technical.vwap:.0f}",))
        if not bullish and offset > 0.4:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.VWAP_INVALIDATION,
                (f"closed {offset:.2f} ATR above VWAP {technical.vwap:.0f}",))

    # Momentum reversal: MACD histogram has crossed against the position, and
    # stayed there for two closed bars by a meaningful amount.
    histogram = technical.macd_histogram
    if histogram is not None and atr:
        previous = _previous_histogram(snapshot, settings)
        threshold = atr * _MACD_FLIP_ATR_FRACTION
        if bullish and histogram <= -threshold and previous is not None and previous < 0:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.MOMENTUM_REVERSAL,
                (f"MACD histogram negative for two bars ({previous:.3f}, {histogram:.3f})",))
        if not bullish and histogram >= threshold and previous is not None and previous > 0:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.MOMENTUM_REVERSAL,
                (f"MACD histogram positive for two bars ({previous:.3f}, {histogram:.3f})",))

    # Option-chain reversal: the OI picture now argues the other way.
    if bullish and metrics.bias == "BEARISH":
        return ExitDecision(
            ExitAction.EXIT, ExitReason.OPTION_CHAIN_REVERSAL,
            ("option chain bias turned bearish: "
             + (metrics.bias_reasons[0] if metrics.bias_reasons else "OI shifted"),))
    if not bullish and metrics.bias == "BULLISH":
        return ExitDecision(
            ExitAction.EXIT, ExitReason.OPTION_CHAIN_REVERSAL,
            ("option chain bias turned bullish: "
             + (metrics.bias_reasons[0] if metrics.bias_reasons else "OI shifted"),))

    # Support or resistance being written against us at the money.
    if bullish and metrics.call_oi_interpretation is OIInterpretation.SHORT_BUILDUP:
        if metrics.call_resistance is not None and atr and metrics.call_resistance - spot < atr:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.OPTION_CHAIN_REVERSAL,
                (f"calls being written into {metrics.call_resistance:.0f}, just overhead",))
    if (settings.strategy.directional_fixes and not bullish
            and metrics.put_oi_interpretation is OIInterpretation.SHORT_BUILDUP):
        if metrics.put_support is not None and atr and spot - metrics.put_support < atr:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.OPTION_CHAIN_REVERSAL,
                (f"puts being written into {metrics.put_support:.0f}, just below",))

    # Volatility event: a spike changes the option's behaviour mid-trade.
    if snapshot.volatility.band is VolatilityBand.EXTREME:
        return ExitDecision(
            ExitAction.EXIT, ExitReason.VOLATILITY_EVENT,
            ("volatility became EXTREME while the position was open",))
    if (snapshot.volatility.vix_change_percent is not None
            and snapshot.volatility.vix_change_percent >= 15.0):
        return ExitDecision(
            ExitAction.EXIT, ExitReason.VOLATILITY_EVENT,
            (f"India VIX up {snapshot.volatility.vix_change_percent:.1f}% on the day",))

    # Stagnation: theta is the cost of being right slowly.
    held = require_aware(now) - position.opened_at
    if held >= timedelta(minutes=_STAGNATION_MINUTES) and atr:
        progress = (spot - position.entry_spot) if bullish else (position.entry_spot - spot)
        if progress < atr * _STAGNATION_ATR_FRACTION:
            return ExitDecision(
                ExitAction.EXIT, ExitReason.TIME_EXIT,
                (f"held {held.seconds // 60} minutes with only {progress:.0f} points "
                 f"of progress against ATR {atr:.0f}",))

    return None


def evaluate(position: PaperPosition, snapshot: MarketSnapshot,
             premium: float | None, settings: Settings,
             now: datetime | None = None) -> ExitDecision:
    """Decide HOLD, EXIT or PARTIAL_EXIT for an open position."""
    if not position.is_open:
        return ExitDecision(ExitAction.HOLD, evidence=("position is already closed",))

    moment = now if now is not None else snapshot.timestamp

    hard = _hard_exits(position, snapshot, premium, settings, moment)
    if hard is not None:
        LOGGER.info("Hard exit: %s", hard.reason)
        return hard

    # Taking profit needs a price. Without a fresh quote a target would close the whole
    # position unpriced (P&L unknown, entries blocked for the day); it is checked again
    # on the next quote instead. Hard stops and time exits above never wait for one.
    target = _target_exits(position, snapshot, settings) if premium is not None else None
    if target is not None and target.action is ExitAction.EXIT:
        return target

    if not _in_soft_exit_grace(position, premium, settings, moment):
        soft = _soft_exits(position, snapshot, settings, moment)
        if soft is not None:
            return soft

    if target is not None:
        return target

    return ExitDecision(
        ExitAction.HOLD,
        evidence=(f"thesis intact: structure {snapshot.structure.structure}, "
                  f"spot {snapshot.spot:.0f} against stop "
                  f"{paper_position.effective_stop(position):.0f}",))


def mandatory_close(position: PaperPosition, snapshot: MarketSnapshot,
                    premium: float | None, settings: Settings) -> ExitDecision:
    """The end-of-day close. Always returns a hard EXIT."""
    return ExitDecision(
        ExitAction.EXIT, ExitReason.END_OF_DAY_EXIT,
        (f"session end/shutdown: closing the paper position at "
         f"{snapshot.timestamp:%H:%M} IST "
         f"(scheduled exit {settings.risk.mandatory_exit_time:%H:%M})",),
        hard=True)
