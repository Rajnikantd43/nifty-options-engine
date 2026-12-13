"""Indicator calculations over CLOSED candles only.

Every function here takes a sequence of candles and uses all of them. Callers
must pass closed bars; `compute()` filters for `closed` as a second line of
defence so a forming bar cannot leak into an average.

Missing-volume handling is explicit. NSE indices publish no traded volume, so
a true volume-weighted average price cannot be computed for NIFTY 50 itself.
Rather than divide by zero, or silently emit a meaningless number, `vwap()`
returns the running mean of the typical price and reports
`volume_weighted=False`. Downstream rules that depend on genuine volume
(relative volume, volume confirmation) return `None` in that case and the
evidence engine simply has one fewer input. Nothing pretends to have data it
does not have.
"""

from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Sequence

from app.config.settings import StrategyConfig
from app.market_data.models import Candle, TechnicalSnapshot
from app.utils.time_utils import combine, regular_session_interval, require_aware


@dataclass(frozen=True)
class VwapResult:
    value: float | None
    volume_weighted: bool


def ema(values: Sequence[float], period: int) -> float | None:
    """Exponential moving average, seeded with a simple average of the first
    `period` values so the result does not depend on how much history exists
    before that point."""
    if period < 1 or len(values) < period:
        return None
    multiplier = 2.0 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = (value - result) * multiplier + result
    return result


def ema_series(values: Sequence[float], period: int) -> list[float]:
    """All EMA values from the first computable bar onward."""
    if period < 1 or len(values) < period:
        return []
    multiplier = 2.0 / (period + 1)
    current = sum(values[:period]) / period
    series = [current]
    for value in values[period:]:
        current = (value - current) * multiplier + current
        series.append(current)
    return series


def rsi(values: Sequence[float], period: int = 14) -> float | None:
    """Wilder's RSI. Returns 100.0 when there are no losses in the window."""
    if period < 1 or len(values) <= period:
        return None
    gains, losses = 0.0, 0.0
    for index in range(1, period + 1):
        change = values[index] - values[index - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    average_gain, average_loss = gains / period, losses / period
    for index in range(period + 1, len(values)):
        change = values[index] - values[index - 1]
        average_gain = (average_gain * (period - 1) + max(change, 0.0)) / period
        average_loss = (average_loss * (period - 1) + max(-change, 0.0)) / period
    if average_loss == 0.0:
        return 100.0 if average_gain > 0.0 else 50.0
    strength = average_gain / average_loss
    return 100.0 - (100.0 / (1.0 + strength))


def macd(values: Sequence[float], fast: int = 12, slow: int = 26,
         signal: int = 9) -> tuple[float | None, float | None, float | None]:
    """MACD line, signal line and histogram.

    The signal line is an EMA of the MACD series, so it needs
    `slow + signal - 1` bars before it exists. Returning the MACD line without
    its signal is correct and expected during warm-up.
    """
    if len(values) < slow:
        return None, None, None
    fast_series = ema_series(values, fast)
    slow_series = ema_series(values, slow)
    if not fast_series or not slow_series:
        return None, None, None
    # Align the two EMA series on their common tail.
    overlap = min(len(fast_series), len(slow_series))
    macd_series = [fast_series[-overlap + index] - slow_series[-overlap + index]
                   for index in range(overlap)]
    macd_value = macd_series[-1]
    if len(macd_series) < signal:
        return macd_value, None, None
    signal_value = ema(macd_series, signal)
    if signal_value is None:
        return macd_value, None, None
    return macd_value, signal_value, macd_value - signal_value


def true_ranges(candles: Sequence[Candle]) -> list[float]:
    """True range per bar, using the previous close as required."""
    if len(candles) < 2:
        return []
    result = []
    for index in range(1, len(candles)):
        current, previous = candles[index], candles[index - 1]
        result.append(max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        ))
    return result


def atr(candles: Sequence[Candle], period: int = 14) -> float | None:
    """Wilder-smoothed Average True Range."""
    ranges = true_ranges(candles)
    if len(ranges) < period:
        return None
    result = sum(ranges[:period]) / period
    for value in ranges[period:]:
        result = (result * (period - 1) + value) / period
    return result


def vwap(candles: Sequence[Candle]) -> VwapResult:
    """Session VWAP when volume exists; otherwise the mean typical price.

    See the module docstring: NIFTY 50 is an index and reports no volume, so
    the volume-weighted form is unavailable for the primary instrument.
    """
    if not candles:
        return VwapResult(None, False)
    total_volume = sum(candle.volume for candle in candles)
    if total_volume > 0:
        weighted = sum(candle.typical_price * candle.volume for candle in candles)
        return VwapResult(weighted / total_volume, True)
    average = sum(candle.typical_price for candle in candles) / len(candles)
    return VwapResult(average, False)


def relative_volume(candles: Sequence[Candle], lookback: int) -> float | None:
    """Latest bar's volume against the mean of the preceding `lookback` bars.

    Returns None when volume is absent, which is the case for index candles.
    """
    if len(candles) < lookback + 1:
        return None
    window = candles[-(lookback + 1):-1]
    baseline = sum(candle.volume for candle in window) / len(window)
    if baseline <= 0:
        return None
    return candles[-1].volume / baseline


def regular_session_bar(candle: Candle) -> bool:
    """Closed intraday bar fully inside normal NSE hours (special sessions excluded)."""
    return candle.closed and regular_session_interval(candle.start, candle.interval_minutes)


def session_candles(candles: Sequence[Candle], day: date) -> list[Candle]:
    """Sorted closed regular-session bars for one IST date."""
    return sorted((candle for candle in candles
                   if require_aware(candle.start).date() == day
                   and regular_session_bar(candle)), key=lambda c: c.start)


def opening_range(candles: Sequence[Candle], day: date,
                  minutes: int) -> tuple[float | None, float | None]:
    """High and low of the first `minutes` of the session.

    Only bars that have closed are considered, and the range is reported only
    once the window is fully covered — a partially formed opening range would
    otherwise be treated as a real level.
    """
    todays = session_candles(candles, day)
    if not todays or minutes <= 0:
        return None, None
    expected = combine(day, time(9, 15))
    end = expected + timedelta(minutes=minutes)
    members: list[Candle] = []
    for candle in todays:
        if candle.start >= end:
            break
        # Missing, overlapping or duplicate bars cannot prove a complete range.
        if candle.start != expected:
            return None, None
        expected = candle.start + timedelta(minutes=candle.interval_minutes)
        if expected > end:
            return None, None
        members.append(candle)
    if not members or expected != end:
        return None, None
    return (max(candle.high for candle in members),
            min(candle.low for candle in members))


def previous_day_levels(candles: Sequence[Candle],
                        day: date) -> tuple[float | None, float | None, float | None]:
    """High, low and close of the most recent session before `day`."""
    earlier = sorted((candle for candle in candles
                      if require_aware(candle.start).date() < day
                      and regular_session_bar(candle)), key=lambda c: c.start)
    if not earlier:
        return None, None, None
    previous_date = require_aware(earlier[-1].start).date()
    bars = [candle for candle in earlier
            if require_aware(candle.start).date() == previous_date]
    if not bars:
        return None, None, None
    return (max(candle.high for candle in bars),
            min(candle.low for candle in bars),
            bars[-1].close)


def compute(candles: Sequence[Candle], config: StrategyConfig,
            day: date | None = None) -> TechnicalSnapshot:
    """Build a full indicator snapshot from closed candles.

    `ready` is False, with `missing` naming the gaps, until every indicator the
    strategy depends on has enough history. No signal may be generated while
    `ready` is False.
    """
    closed = [candle for candle in candles if candle.closed]
    closed.sort(key=lambda candle: candle.start)
    if not closed:
        return TechnicalSnapshot(ready=False, missing=("no closed candles",))

    trading_day = day if day is not None else require_aware(closed[-1].start).date()
    todays = session_candles(closed, trading_day)
    closes = [candle.close for candle in closed]

    ema_fast = ema(closes, config.ema_fast)
    ema_mid = ema(closes, config.ema_mid)
    ema_slow = ema(closes, config.ema_slow)
    rsi_value = rsi(closes, config.rsi_period)
    macd_value, macd_signal, macd_histogram = macd(
        closes, config.macd_fast, config.macd_slow, config.macd_signal)
    atr_value = atr(closed, config.atr_period)

    # VWAP is a session measure: it must be anchored to today's open, never to
    # the start of the warm-up history.
    vwap_result = vwap(todays)

    previous_high, previous_low, previous_close = previous_day_levels(closed, trading_day)
    range_high, range_low = opening_range(closed, trading_day, config.opening_range_minutes)

    last_close = closes[-1]
    distance = None if vwap_result.value is None else last_close - vwap_result.value
    distance_atr = (None if distance is None or not atr_value
                    else distance / atr_value)

    missing: list[str] = []
    for name, value in (("EMA%d" % config.ema_fast, ema_fast),
                        ("EMA%d" % config.ema_mid, ema_mid),
                        ("EMA%d" % config.ema_slow, ema_slow),
                        ("RSI%d" % config.rsi_period, rsi_value),
                        ("MACD", macd_value),
                        ("MACD signal", macd_signal),
                        ("ATR%d" % config.atr_period, atr_value),
                        ("VWAP", vwap_result.value)):
        if value is None:
            missing.append(name)
    if len(closed) < config.warmup_candles_needed():
        missing.append(f"only {len(closed)} of {config.warmup_candles_needed()} warm-up candles")

    return TechnicalSnapshot(
        ema_fast=ema_fast,
        ema_mid=ema_mid,
        ema_slow=ema_slow,
        vwap=vwap_result.value,
        rsi=rsi_value,
        macd=macd_value,
        macd_signal=macd_signal,
        macd_histogram=macd_histogram,
        atr=atr_value,
        vwap_volume_weighted=vwap_result.volume_weighted,
        day_open=(todays[0].open if todays and todays[0].start == combine(trading_day, time(9, 15)) else None),
        day_high=max(candle.high for candle in todays) if todays else None,
        day_low=min(candle.low for candle in todays) if todays else None,
        previous_day_high=previous_high,
        previous_day_low=previous_low,
        previous_day_close=previous_close,
        opening_range_high=range_high,
        opening_range_low=range_low,
        distance_from_vwap=distance,
        distance_from_vwap_atr=distance_atr,
        relative_volume=relative_volume(closed, config.volume_lookback),
        candles_used=len(closed),
        ready=not missing,
        missing=tuple(missing),
    )
