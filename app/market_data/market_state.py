"""Thread-safe shared state between the feed thread and the analysis loop.

The feed thread writes; the scheduler thread reads. Every accessor takes the
lock and returns immutable snapshots or copies, so the analysis loop can never
observe a half-updated view of the market.
"""

import threading
from datetime import datetime
from typing import Iterable

from app.config.settings import Settings
from app.market_data.candle_builder import CandleBuilder
from app.market_data.models import (
    Candle, OptionChainSnapshot, Tick,
)
from app.utils.logging import get_logger
from app.utils.time_utils import now_ist, require_aware

LOGGER = get_logger("state")


class MarketState:
    """Latest quotes, candle builders and the current option chain."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.RLock()

        underlying = settings.instruments.underlying_key
        interval = settings.strategy.analysis_interval_minutes

        # Indices carry no traded volume, so their builders are told so
        # explicitly rather than inferring it from a run of zeros.
        self._underlying_1m = CandleBuilder(underlying, 1, has_volume=False)
        self._underlying_analysis = CandleBuilder(underlying, interval, has_volume=False)

        self._ticks: dict[str, Tick] = {}
        self._vix_history: list[tuple[datetime, float]] = []
        self._chain: OptionChainSnapshot | None = None
        self._chain_previous: OptionChainSnapshot | None = None
        self._expiry: str | None = None
        self._segment_status: dict[str, str] = {}
        self._tick_count = 0
        # Observability only (18 Nov): records NSE_FO quotes; never changes a tick or a decision.
        from app.market_data.quote_log import QuoteLog
        self.quote_log = QuoteLog.from_settings(settings)

    # ------------------------------------------------------------------ writes

    def on_tick(self, tick: Tick) -> list[Candle]:
        """Record a tick and return any analysis-interval bars it closed."""
        try:                                   # telemetry is isolated: it can never drop or delay a tick
            self.quote_log.observe(tick)      # O(1), non-blocking; outside the lock
        except Exception:
            pass
        with self._lock:
            self._tick_count += 1
            previous = self._ticks.get(tick.instrument_key)
            if previous is not None and require_aware(tick.timestamp) < require_aware(previous.timestamp):
                # Keep the newest quote as "latest"; the builder still sees the
                # tick so it can count it as late rather than silently drop it.
                pass
            else:
                self._ticks[tick.instrument_key] = tick

            if tick.instrument_key == self.settings.instruments.vix_key:
                self._record_vix(tick)
                return []

            if tick.instrument_key != self.settings.instruments.underlying_key:
                return []

            self._underlying_1m.add_tick(tick)
            return self._underlying_analysis.add_tick(tick)

    def _record_vix(self, tick: Tick) -> None:
        self._vix_history.append((require_aware(tick.timestamp), tick.last_price))
        if len(self._vix_history) > 2000:
            del self._vix_history[:1000]

    def on_segment_status(self, statuses: dict[str, str]) -> None:
        with self._lock:
            self._segment_status.update(statuses)

    def close_due_candles(self, now: datetime | None = None) -> list[Candle]:
        """Seal bars whose boundary has passed. Returns analysis-interval bars."""
        moment = now if now is not None else now_ist()
        with self._lock:
            self._underlying_1m.close_due(moment)
            return self._underlying_analysis.close_due(moment)

    def flush_candles(self) -> list[Candle]:
        with self._lock:
            # Shutdown does not turn a partial interval into a completed bar.
            moment = now_ist()
            self._underlying_1m.close_due(moment)
            return self._underlying_analysis.close_due(moment)

    def seed_candles(self, one_minute: Iterable[Candle], analysis: Iterable[Candle]) -> tuple[int, int]:
        with self._lock:
            return (self._underlying_1m.seed(one_minute),
                    self._underlying_analysis.seed(analysis))

    def set_option_chain(self, chain: OptionChainSnapshot) -> None:
        """Store a chain read, retaining the previous one for change detection."""
        with self._lock:
            if self._chain is not None and self._chain.fetched_at != chain.fetched_at:
                self._chain_previous = self._chain
            self._chain = chain
            self._expiry = chain.expiry

    def set_expiry(self, expiry: str) -> None:
        with self._lock:
            self._expiry = expiry

    def reset_volume_anchors(self) -> None:
        """Called after a feed reconnect so cumulative volume is re-baselined."""
        with self._lock:
            self._underlying_1m.reset_volume_anchor()
            self._underlying_analysis.reset_volume_anchor()

    # ------------------------------------------------------------------- reads

    def latest_tick(self, instrument_key: str, timeout: float | None = None) -> Tick | None:
        acquired = self._lock.acquire() if timeout is None else self._lock.acquire(timeout=timeout)
        if not acquired:
            return None  # unavailable is never a fresh quote
        try:
            return self._ticks.get(instrument_key)
        finally:
            self._lock.release()

    @property
    def spot(self) -> float | None:
        tick = self.latest_tick(self.settings.instruments.underlying_key)
        if tick is not None:
            return tick.last_price
        with self._lock:
            last = self._underlying_analysis.last_closed
            forming = self._underlying_analysis.forming
        if forming is not None:
            return forming.close
        return last.close if last is not None else None

    @property
    def underlying_updated_at(self) -> datetime | None:
        tick = self.latest_tick(self.settings.instruments.underlying_key)
        return tick.timestamp if tick is not None else None

    @property
    def vix(self) -> float | None:
        tick = self.latest_tick(self.settings.instruments.vix_key)
        return tick.last_price if tick is not None else None

    @property
    def vix_updated_at(self) -> datetime | None:
        tick = self.latest_tick(self.settings.instruments.vix_key)
        return tick.timestamp if tick is not None else None

    def vix_change(self) -> tuple[float | None, float | None]:
        """VIX change and percentage change against the previous close."""
        tick = self.latest_tick(self.settings.instruments.vix_key)
        if tick is None:
            return None, None
        return tick.change, tick.change_percent

    def vix_short_term_change(self, minutes: int = 15) -> float | None:
        """Change over the recent window, or None when history is too short."""
        with self._lock:
            history = list(self._vix_history)
        if len(history) < 2:
            return None
        newest_time, newest_value = history[-1]
        cutoff = newest_time.timestamp() - minutes * 60
        baseline: float | None = None
        for moment, value in history:
            if moment.timestamp() <= cutoff:
                baseline = value
            else:
                break
        if baseline is None:
            return None
        return newest_value - baseline

    def closed_candles(self) -> tuple[Candle, ...]:
        with self._lock:
            return self._underlying_analysis.closed_candles

    def closed_candles_1m(self, timeout: float | None = None) -> tuple[Candle, ...] | None:
        """With `timeout`, None when the lock is not acquired (PR07: the entry
        guard must not wait unboundedly while it holds the position lock)."""
        acquired = self._lock.acquire() if timeout is None else self._lock.acquire(timeout=timeout)
        if not acquired:
            return None
        try:
            return self._underlying_1m.closed_candles
        finally:
            self._lock.release()

    def last_closed_candle(self) -> Candle | None:
        with self._lock:
            return self._underlying_analysis.last_closed

    def analysis_coverage(self, start: datetime):
        """Tick coverage of a live analysis bar (None for seeded/unobserved bars)."""
        with self._lock:
            return self._underlying_analysis.coverage(start)

    def forming_candle(self) -> Candle | None:
        """Exposed for the console line only. Never for a trading decision."""
        with self._lock:
            forming = self._underlying_analysis.forming
            return forming.copy() if forming is not None else None

    @property
    def option_chain(self) -> OptionChainSnapshot | None:
        with self._lock:
            return self._chain

    @property
    def previous_option_chain(self) -> OptionChainSnapshot | None:
        with self._lock:
            return self._chain_previous

    @property
    def option_chain_updated_at(self) -> datetime | None:
        with self._lock:
            return self._chain.fetched_at if self._chain is not None else None

    @property
    def expiry(self) -> str | None:
        with self._lock:
            return self._expiry

    @property
    def segment_status(self) -> dict[str, str]:
        with self._lock:
            return dict(self._segment_status)

    def candle_stats(self) -> dict[str, int]:
        with self._lock:
            stats = self._underlying_analysis.stats()
            stats["one_minute_closed"] = len(self._underlying_1m)
            stats["ticks"] = self._tick_count
            return stats
