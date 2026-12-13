"""Build 1-minute and 5-minute candles from a live tick stream.

The single most important rule in this module: a candle is analysable only
once `closed is True`, and a candle closes only when wall-clock time has
passed its end boundary. The 09:15-09:20 bar is therefore never evaluated
before 09:20. Nothing here can be talked into returning a forming bar.

Two consequences follow, and both are deliberate:

* A closed candle is **immutable**. A tick that arrives late, belonging to an
  already-closed bucket, is counted and discarded rather than merged. Merging
  would retroactively change a bar that may already have produced an alert,
  which is a form of look-ahead corruption.
* Gaps are **not** filled with synthetic bars. If no tick arrives for a
  bucket, no candle exists for it. Fabricating a flat bar would invent price
  data the exchange never published.

Volume handling: Upstox reports `vtt` as the cumulative traded volume for the
day, so a bar's volume is the increase across the bar. NSE indices report no
volume at all, so `has_volume` is False for them and bar volume stays 0 while
`volume_is_real` reports False. Downstream code must branch on that rather
than treat 0 as a real reading.
"""

from collections import deque
from datetime import datetime, timedelta
from typing import Deque, Iterable, Sequence

from app.market_data.models import Candle, Tick
from app.utils.logging import get_logger
from app.utils.time_utils import floor_to_interval, require_aware

LOGGER = get_logger("candles")

# A short grace period lets ticks already in flight land in the bar they belong
# to before it is sealed. The scheduler also runs analysis a moment after the
# boundary, so this is belt and braces.
DEFAULT_GRACE_SECONDS = 1.0

_MAX_HISTORY = 1500


class CandleBuilder:
    """Aggregates ticks for one instrument at one interval."""

    def __init__(
        self,
        instrument_key: str,
        interval_minutes: int,
        has_volume: bool = True,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        max_history: int = _MAX_HISTORY,
    ) -> None:
        self.instrument_key = instrument_key
        self.interval_minutes = interval_minutes
        self.has_volume = has_volume
        self.grace_seconds = grace_seconds
        self._closed: Deque[Candle] = deque(maxlen=max_history)
        self._current: Candle | None = None
        self._last_cumulative_volume: int | None = None
        self._last_tick_key: tuple[int, float, int] | None = None

        self.duplicate_ticks = 0
        self.late_ticks = 0
        self.gap_buckets = 0
        # 11 Nov 2026 (P0 data-quality gate): per-bar tick coverage of LIVE bars only,
        # bar start -> [first tick, last tick, longest silence in seconds]. Seeded bars
        # have none, so they can never be certified as fully observed.
        self._coverage: dict[datetime, list] = {}
        self._max_history = max_history

    # ---------------------------------------------------------------- reading

    @property
    def closed_candles(self) -> tuple[Candle, ...]:
        return tuple(self._closed)

    @property
    def last_closed(self) -> Candle | None:
        return self._closed[-1] if self._closed else None

    @property
    def forming(self) -> Candle | None:
        """The in-progress bar. Never pass this to the strategy."""
        return self._current

    @property
    def volume_is_real(self) -> bool:
        return self.has_volume

    def __len__(self) -> int:
        return len(self._closed)

    # ---------------------------------------------------------------- seeding

    def seed(self, candles: Iterable[Candle]) -> int:
        """Load historical bars for indicator warm-up.

        Seeded bars are marked closed. Any bar at or after the currently
        forming bucket is rejected, because accepting it would import a bar
        the live stream is still building — a look-ahead hazard.
        """
        boundary = self._current.start if self._current is not None else None
        added = 0
        for candle in sorted(candles, key=lambda item: item.start):
            start = require_aware(candle.start)
            if boundary is not None and start >= boundary:
                continue
            if self._closed and start <= self._closed[-1].start:
                continue  # already known, or out of order
            sealed = candle.copy()
            sealed.start = start
            sealed.closed = True
            sealed.interval_minutes = self.interval_minutes
            sealed.instrument_key = self.instrument_key
            self._closed.append(sealed)
            added += 1
        return added

    # ---------------------------------------------------------------- writing

    def add_tick(self, tick: Tick) -> list[Candle]:
        """Fold one tick in. Returns bars that became final as a result."""
        if tick.instrument_key != self.instrument_key:
            return []
        timestamp = require_aware(tick.timestamp)
        bucket = floor_to_interval(timestamp, self.interval_minutes)
        if self._closed and bucket <= self._closed[-1].start:
            self.late_ticks += 1
            return []

        identity = (
            int(timestamp.timestamp() * 1000),
            tick.last_price,
            -1 if tick.volume_today is None else tick.volume_today,
        )
        if identity == self._last_tick_key:
            self.duplicate_ticks += 1
            return []
        self._last_tick_key = identity

        finished: list[Candle] = []

        if self._current is not None and bucket < self._current.start:
            # Out-of-order or late tick for a sealed bucket: never rewrite it.
            self.late_ticks += 1
            LOGGER.debug("Late tick for %s ignored (bucket %s)", self.instrument_key, bucket)
            return []

        if self._current is not None and bucket > self._current.start:
            sealed = self._seal_current()
            finished.append(sealed)
            self._current = None
            # Count the empty buckets between the sealed bar and this tick.
            elapsed = (bucket - sealed.start).total_seconds() / 60.0
            gap = int(elapsed / self.interval_minutes) - 1
            if gap > 0:
                self.gap_buckets += gap
                LOGGER.debug("%d empty %dm bucket(s) for %s; not fabricated",
                             gap, self.interval_minutes, self.instrument_key)

        volume_delta = self._volume_delta(tick)
        self._record_coverage(bucket, timestamp)

        if self._current is None:
            self._current = Candle(
                instrument_key=self.instrument_key,
                start=bucket,
                interval_minutes=self.interval_minutes,
                open=tick.last_price,
                high=tick.last_price,
                low=tick.last_price,
                close=tick.last_price,
                volume=volume_delta,
                turnover=tick.last_price * volume_delta,
                tick_count=1,
                closed=False,
            )
        else:
            candle = self._current
            candle.high = max(candle.high, tick.last_price)
            candle.low = min(candle.low, tick.last_price)
            candle.close = tick.last_price
            candle.volume += volume_delta
            candle.turnover += tick.last_price * volume_delta
            candle.tick_count += 1

        return finished

    def _volume_delta(self, tick: Tick) -> int:
        """Convert cumulative day volume into this bar's increment."""
        if not self.has_volume or tick.volume_today is None:
            return 0
        cumulative = tick.volume_today
        previous = self._last_cumulative_volume
        self._last_cumulative_volume = cumulative
        if previous is None:
            # First tick of the session (or after a reconnect): the cumulative
            # total is not attributable to this bar, so contribute nothing.
            return 0
        if cumulative < previous:
            # A counter reset, usually a new session. Re-anchor silently.
            return 0
        return cumulative - previous

    def _record_coverage(self, bucket: datetime, timestamp: datetime) -> None:
        """Track when ticks arrived inside a live bar (observation only, never data)."""
        cover = self._coverage.get(bucket)
        if cover is None:
            self._coverage[bucket] = [timestamp, timestamp, 0.0]
            if len(self._coverage) > self._max_history:
                del self._coverage[min(self._coverage)]
            return
        if timestamp < cover[0]:
            cover[0] = timestamp
        if timestamp > cover[1]:
            cover[2] = max(cover[2], (timestamp - cover[1]).total_seconds())
            cover[1] = timestamp

    def coverage(self, start: datetime) -> tuple[datetime, datetime, float] | None:
        """(first tick, last tick, longest silence s) of a LIVE bar; None if not live-built."""
        cover = self._coverage.get(require_aware(start))
        return tuple(cover) if cover is not None else None

    def _current_end(self, candle: Candle) -> datetime:
        return candle.start + timedelta(minutes=self.interval_minutes)

    def _seal_current(self) -> Candle:
        candle = self._current
        assert candle is not None
        candle.closed = True
        self._closed.append(candle)
        return candle

    def close_due(self, now: datetime) -> list[Candle]:
        """Seal the forming bar if its boundary has passed.

        Called by the scheduler so a bar closes on time even when the next tick
        is late or the feed has dropped.
        """
        if self._current is None:
            return []
        now = require_aware(now)
        end = self._current_end(self._current)
        if now < end + timedelta(seconds=self.grace_seconds):
            return []
        sealed = self._seal_current()
        self._current = None
        return [sealed]

    def flush(self) -> list[Candle]:
        """Seal whatever is forming, regardless of the clock.

        Used only at market close and on shutdown. The resulting bar is marked
        closed but may cover a partial interval, so it is written to CSV and
        never used to open a new position.
        """
        if self._current is None:
            return []
        sealed = self._seal_current()
        self._current = None
        self._last_cumulative_volume = None
        return [sealed]

    def reset_volume_anchor(self) -> None:
        """Forget the cumulative-volume baseline after a feed reconnect."""
        self._last_cumulative_volume = None

    def candle_at(self, start: datetime) -> Candle | None:
        target = require_aware(start)
        for candle in reversed(self._closed):
            if candle.start == target:
                return candle
        return None

    def stats(self) -> dict[str, int]:
        return {
            "closed": len(self._closed),
            "duplicate_ticks": self.duplicate_ticks,
            "late_ticks": self.late_ticks,
            "gap_buckets": self.gap_buckets,
        }


def candles_from_rows(instrument_key: str, interval_minutes: int,
                      rows: Sequence[Sequence[object]], has_volume: bool = True) -> list[Candle]:
    """Convert Upstox candle rows into `Candle` objects, all marked closed.

    Row layout per the V3 documentation:
        [timestamp, open, high, low, close, volume, open_interest]
    Rows whose numbers do not parse are dropped, not guessed.
    """
    from app.utils.time_utils import parse_iso  # local import avoids a cycle

    result: list[Candle] = []
    for row in rows:
        if len(row) < 6:
            continue
        try:
            start = parse_iso(str(row[0]))
            open_, high, low, close = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))
            volume = int(float(row[5])) if has_volume else 0
        except (TypeError, ValueError):
            continue
        import math
        if (not all(math.isfinite(v) for v in (open_, high, low, close))
                or low <= 0 or high < max(open_, close) or low > min(open_, close)):
            continue
        result.append(Candle(
            instrument_key=instrument_key,
            start=start,
            interval_minutes=interval_minutes,
            open=open_, high=high, low=low, close=close,
            volume=max(volume, 0),
            turnover=close * max(volume, 0),
            tick_count=0,
            closed=True,
        ))
    result.sort(key=lambda candle: candle.start)
    return result


def resample(candles: Sequence[Candle], interval_minutes: int) -> list[Candle]:
    """Aggregate closed bars into a longer interval.

    Only whole, fully-populated groups are emitted, so a trailing partial
    group is withheld rather than published as a complete bar.
    """
    if not candles:
        return []
    source_interval = candles[0].interval_minutes
    if interval_minutes % source_interval != 0:
        raise ValueError("Target interval must be a multiple of the source interval.")
    per_group = interval_minutes // source_interval

    groups: dict[datetime, list[Candle]] = {}
    for candle in sorted(candles, key=lambda item: item.start):
        if not candle.closed:
            continue
        groups.setdefault(floor_to_interval(candle.start, interval_minutes), []).append(candle)

    result: list[Candle] = []
    for start in sorted(groups):
        members = groups[start]
        if len(members) != per_group:
            continue
        if any(member.start != start + timedelta(minutes=i * source_interval)
               or member.interval_minutes != source_interval
               or member.instrument_key != members[0].instrument_key
               for i, member in enumerate(members)):
            continue
        result.append(Candle(
            instrument_key=members[0].instrument_key,
            start=start,
            interval_minutes=interval_minutes,
            open=members[0].open,
            high=max(item.high for item in members),
            low=min(item.low for item in members),
            close=members[-1].close,
            volume=sum(item.volume for item in members),
            turnover=sum(item.turnover for item in members),
            tick_count=sum(item.tick_count for item in members),
            closed=True,
        ))
    return result
