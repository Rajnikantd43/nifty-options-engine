"""Fail-closed data-quality gate for the decision candle (P0, 11 Nov 2026).

The 11 Nov audit showed the engine sometimes decided on 5-minute bars built from incomplete tick
streams (feed drops, restarts): against official exchange bars they were off by up to 21 points.
Lost ticks cannot be recovered, so the only safe response is to refuse NEW ENTRIES on such a bar.

`assess()` returns the reasons a decision candle is not fit for an entry; an empty tuple means it
passed every check. The reasons are added to the HealthReport's blocking reasons, which already force
NO_TRADE for entries only: open-position exits, the independent risk worker and broker
reconciliation do not consult them. Nothing here synthesises ticks or candles.

A candle is accepted only if ALL of these hold:
  1. timestamp: timezone-aware IST, on an interval boundary, closed, right interval;
  2. observed live: built from live ticks (seeded/REST bars carry no tick coverage = unverified);
  3. continuity: the engine was live and the feed's current connection began before the bar started;
  4. tick coverage: first tick, last tick and every silence inside the bar within the feed's staleness
     budget, and a positive tick count;
  5. minutes: every expected 1-minute bar exists, is closed and has ticks;
  6. OHLC: finite, positive, low <= open/close <= high, and equal to the aggregated minutes within a
     small tolerance.
"""
import math
from datetime import datetime, timedelta

from app.utils.logging import get_logger

LOGGER = get_logger("candle_quality")
PREFIX = "CANDLE_QUALITY"
IST_OFFSET = timedelta(hours=5, minutes=30)
OHLC_TOLERANCE = 0.06            # the session monitor's own threshold (research/lab/recent_sessions)


def _hm(moment: datetime) -> str:
    return moment.strftime("%H:%M:%S")


def assess(candle, minutes, coverage, *, connected_since, live_since, interval_minutes,
           max_silence_seconds, tolerance=OHLC_TOLERANCE) -> tuple[str, ...]:
    """Reasons the decision candle may not be used for an entry ((), when it passes)."""
    if candle is None:
        return ()                                   # "no closed analysis candle" is reported elsewhere
    start = candle.start
    # 1. timestamp
    if (start.tzinfo is None or start.utcoffset() != IST_OFFSET or start.second or start.microsecond
            or start.minute % interval_minutes or not candle.closed
            or candle.interval_minutes != interval_minutes):
        return (f"{PREFIX}: decision candle {start} has an invalid timestamp or is not a closed "
                f"{interval_minutes}m bar",)
    end = start + timedelta(minutes=interval_minutes)
    label = start.strftime("%H:%M")
    reasons = []
    # 2. observed live
    if coverage is None:
        return (f"{PREFIX}: {label} bar was not built from live ticks (unverified)",)
    first, last, silence = coverage
    # 3. continuity of the feed across the whole bar
    if live_since is None or live_since > start:
        reasons.append(f"{PREFIX}: {label} bar began before the engine was live")
    if connected_since is None:
        reasons.append(f"{PREFIX}: {label} bar has no recorded feed connection")
    elif connected_since > start:
        reasons.append(f"{PREFIX}: feed (re)connected at {_hm(connected_since)}, inside the {label} bar")
    # 4. tick coverage
    if candle.tick_count <= 0:
        reasons.append(f"{PREFIX}: {label} bar has no ticks")
    lead = (first - start).total_seconds()
    tail = (end - last).total_seconds()
    if lead > max_silence_seconds:
        reasons.append(f"{PREFIX}: first tick {lead:.0f}s after the {label} bar opened")
    if tail > max_silence_seconds:
        reasons.append(f"{PREFIX}: last tick {tail:.0f}s before the {label} bar closed")
    if silence > max_silence_seconds:
        reasons.append(f"{PREFIX}: {silence:.0f}s without ticks inside the {label} bar")
    # 5. minutes
    by_start = {m.start: m for m in (minutes or ()) if m.closed and m.interval_minutes == 1}
    parts = [by_start.get(start + timedelta(minutes=i)) for i in range(interval_minutes)]
    missing = [(start + timedelta(minutes=i)).strftime("%H:%M") for i, p in enumerate(parts)
               if p is None or p.tick_count <= 0]
    if missing:
        reasons.append(f"{PREFIX}: minute bars missing or empty: {', '.join(missing)}")
    # 6. OHLC
    values = (candle.open, candle.high, candle.low, candle.close)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in values) or not (
            candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high):
        reasons.append(f"{PREFIX}: {label} bar OHLC is invalid")
    elif not missing:
        agg = (parts[0].open, max(p.high for p in parts), min(p.low for p in parts), parts[-1].close)
        diffs = [f"{name}={abs(a - b):.2f}" for name, a, b in zip("OHLC", values, agg) if abs(a - b) > tolerance]
        if diffs:
            reasons.append(f"{PREFIX}: {label} bar disagrees with its minute bars ({', '.join(diffs)})")
    return tuple(reasons)


class CandleQualityGate:
    """Applies `assess` each cycle and logs every rejection and the recovery after it, once each."""

    def __init__(self, journal_event=None):
        self.journal_event = journal_event          # callable(level, source, message) or None
        self.rejected_since = None                  # start of the first rejected bar of the episode
        self.last_logged = None
        self.rejections = 0

    def check(self, candle, minutes, coverage, **kwargs) -> tuple[str, ...]:
        reasons = assess(candle, minutes, coverage, **kwargs)
        start = candle.start if candle is not None else None
        if reasons:
            if start != self.last_logged:
                self.rejections += 1
                self.last_logged = start
                if self.rejected_since is None:
                    self.rejected_since = start
                message = "entries blocked: " + "; ".join(reasons)
                LOGGER.warning(message)
                self._journal("WARNING", message)
        elif self.rejected_since is not None and candle is not None:
            message = (f"entries re-enabled: {start:%H:%M} bar passed every data-quality check "
                       f"(blocked since the {self.rejected_since:%H:%M} bar)")
            LOGGER.info(message)
            self._journal("INFO", message)
            self.rejected_since = None
            self.last_logged = None
        return reasons

    def _journal(self, level, message):
        if self.journal_event is None:
            return
        try:
            self.journal_event(level, "candle_quality", message)
        except Exception:                           # logging must never break the trading cycle
            LOGGER.exception("candle-quality journal event could not be written")
