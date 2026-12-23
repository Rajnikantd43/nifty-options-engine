"""Market structure classification from closed candles.

Swing detection uses a fractal rule: a bar is a swing high when its high
exceeds the highs of `lookback` bars on each side. Two guards keep it from
being hypersensitive, which is the usual failure mode of naive pivot code:

* A swing must be at least `swing_min_atr_fraction * ATR` away from the
  previous swing of the same type, so one-tick wiggles are not "structure".
* Confirmation requires `lookback` bars to have closed *after* the pivot.
  A pivot is therefore never confirmed using bars that do not exist yet, which
  is the same no-look-ahead rule the candle engine enforces.

Both parameters are configurable.
"""

from typing import Sequence

from app.config.settings import StrategyConfig
from app.market_data.models import Candle, MarketStructure, StructureSnapshot, Swing


def find_swings(candles: Sequence[Candle], lookback: int,
                min_distance: float = 0.0) -> tuple[list[Swing], list[Swing]]:
    """Confirmed swing highs and lows, oldest first."""
    highs: list[Swing] = []
    lows: list[Swing] = []
    if lookback < 1 or len(candles) < 2 * lookback + 1:
        return highs, lows

    for index in range(lookback, len(candles) - lookback):
        candle = candles[index]
        window = candles[index - lookback:index + lookback + 1]

        # Strictly greater than the left side and at least equal on the right
        # avoids rejecting a genuine pivot that has an equal neighbour.
        left = window[:lookback]
        right = window[lookback + 1:]

        if (all(candle.high > item.high for item in left)
                and all(candle.high >= item.high for item in right)):
            if not highs or abs(candle.high - highs[-1].price) >= min_distance:
                highs.append(Swing(candle.start, candle.high, is_high=True))

        if (all(candle.low < item.low for item in left)
                and all(candle.low <= item.low for item in right)):
            if not lows or abs(candle.low - lows[-1].price) >= min_distance:
                lows.append(Swing(candle.start, candle.low, is_high=False))

    return highs, lows


def _rising(values: Sequence[float]) -> bool:
    return len(values) >= 2 and all(
        values[index] > values[index - 1] for index in range(1, len(values)))


def _falling(values: Sequence[float]) -> bool:
    return len(values) >= 2 and all(
        values[index] < values[index - 1] for index in range(1, len(values)))


def classify(candles: Sequence[Candle], config: StrategyConfig,
             atr: float | None = None) -> StructureSnapshot:
    """Classify structure over the configured lookback window."""
    closed = [candle for candle in candles if candle.closed]
    if len(closed) < 2 * config.swing_lookback + 1:
        return StructureSnapshot(
            structure=MarketStructure.UNCLEAR,
            evidence=("insufficient closed candles for swing detection",),
        )

    window = closed[-config.structure_lookback_candles:]
    min_distance = (atr or 0.0) * config.swing_min_atr_fraction
    highs, lows = find_swings(window, config.swing_lookback, min_distance)

    last_close = window[-1].close
    range_high = max(candle.high for candle in window)
    range_low = min(candle.low for candle in window)
    evidence: list[str] = []

    recent_highs = [swing.price for swing in highs[-3:]]
    recent_lows = [swing.price for swing in lows[-3:]]
    last_high = recent_highs[-1] if recent_highs else None
    last_low = recent_lows[-1] if recent_lows else None

    higher_highs = _rising(recent_highs)
    higher_lows = _rising(recent_lows)
    lower_highs = _falling(recent_highs)
    lower_lows = _falling(recent_lows)

    if higher_highs:
        evidence.append(f"higher highs across {len(recent_highs)} swings")
    if higher_lows:
        evidence.append(f"higher lows across {len(recent_lows)} swings")
    if lower_highs:
        evidence.append(f"lower highs across {len(recent_highs)} swings")
    if lower_lows:
        evidence.append(f"lower lows across {len(recent_lows)} swings")

    # Consolidation: the whole window fits inside a small multiple of ATR.
    span = range_high - range_low
    consolidating = bool(atr) and span < (atr or 0.0) * config.min_range_atr_multiple * 2.0
    if consolidating:
        evidence.append(f"window range {span:.1f} is narrow against ATR {atr:.1f}")

    # Breakout: price closed beyond the last confirmed swing on the relevant side.
    breakout_up = last_high is not None and last_close > last_high
    breakout_down = last_low is not None and last_close < last_low

    # Failed breakout: price traded beyond the swing *recently* and closed back
    # inside. The comparison window is deliberately the last few bars, not the
    # whole lookback: in any uptrend the oldest bars sit below the newest swing
    # low, so using the window extreme would report a failed breakdown on every
    # healthy trend.
    recent = window[-(config.swing_lookback + 1):]
    recent_high = max(candle.high for candle in recent)
    recent_low = min(candle.low for candle in recent)
    failed_up = last_high is not None and recent_high > last_high and last_close < last_high
    failed_down = last_low is not None and recent_low < last_low and last_close > last_low
    failed_breakout = failed_up or failed_down
    if failed_up:
        evidence.append(f"traded above {last_high:.1f} but closed back below it")
    if failed_down:
        evidence.append(f"traded below {last_low:.1f} but closed back above it")

    # Retest: price is sitting within a fraction of ATR of a confirmed swing.
    tolerance = (atr or 0.0) * 0.35
    retest = bool(tolerance) and any(
        abs(last_close - swing.price) <= tolerance
        for swing in ([highs[-1]] if highs else []) + ([lows[-1]] if lows else []))
    if retest:
        evidence.append("price is retesting the most recent swing level")

    if breakout_up and not failed_breakout:
        structure = MarketStructure.BREAKOUT_UP
        evidence.append(f"closed {last_close:.1f} above swing high {last_high:.1f}")
    elif breakout_down and not failed_breakout:
        structure = MarketStructure.BREAKOUT_DOWN
        evidence.append(f"closed {last_close:.1f} below swing low {last_low:.1f}")
    elif higher_highs and higher_lows:
        structure = MarketStructure.HH_HL
    elif lower_highs and lower_lows:
        structure = MarketStructure.LH_LL
    elif consolidating or (len(recent_highs) >= 2 and len(recent_lows) >= 2):
        # Two-sided swings with no consistent direction is a range, not a trend.
        structure = MarketStructure.RANGE
        if not consolidating:
            evidence.append("swings are two-sided with no consistent direction")
    else:
        structure = MarketStructure.UNCLEAR
        evidence.append("no confirmed swing sequence")

    return StructureSnapshot(
        structure=structure,
        swing_highs=tuple(highs),
        swing_lows=tuple(lows),
        last_swing_high=last_high,
        last_swing_low=last_low,
        consolidating=consolidating,
        failed_breakout=failed_breakout,
        failed_breakout_up=failed_up,
        failed_breakout_down=failed_down,
        retest=retest,
        range_high=range_high,
        range_low=range_low,
        evidence=tuple(evidence),
    )


def is_bullish(structure: MarketStructure) -> bool:
    return structure in (MarketStructure.HH_HL, MarketStructure.BREAKOUT_UP)


def is_bearish(structure: MarketStructure) -> bool:
    return structure in (MarketStructure.LH_LL, MarketStructure.BREAKOUT_DOWN)
