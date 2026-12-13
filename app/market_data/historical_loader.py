"""Historical warm-up so indicators start with enough data.

No signal may be generated until every indicator is READY. That requires
`StrategyConfig.warmup_candles_needed()` closed bars, which with the default
periods is 100 five-minute bars — more than a single session contains. So
warm-up pulls several prior sessions from the historical endpoint and tops up
with today's intraday bars.

Look-ahead safety: only bars that started strictly before the currently forming
bucket are accepted, and the intraday endpoint's final bar is dropped because
it is the bar still being built.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.broker.upstox import BrokerError, UpstoxClient
from app.config.settings import Settings
from app.market_data.candle_builder import candles_from_rows
from app.market_data.models import Candle
from app.utils.logging import get_logger
from app.utils.time_utils import floor_to_interval, now_ist, require_aware

LOGGER = get_logger("warmup")

# Calendar days to reach back for. Generous, because holidays and weekends mean
# calendar days and trading days diverge quickly.
_LOOKBACK_DAYS = 20
_MAX_LOOKBACK_DAYS = 60


@dataclass
class WarmupResult:
    analysis_candles: list[Candle]
    minute_candles: list[Candle]
    ready: bool
    required: int
    loaded: int
    sources: tuple[str, ...]
    error: str = ""

    @property
    def summary(self) -> str:
        if self.ready:
            return f"{self.loaded} of {self.required} candles loaded"
        return (f"only {self.loaded} of {self.required} candles loaded"
                + (f": {self.error}" if self.error else ""))


class HistoricalLoader:
    """Fetches prior candles to initialise the indicator set."""

    def __init__(self, settings: Settings, client: UpstoxClient) -> None:
        self.settings = settings
        self.client = client

    def _interval(self) -> int:
        return self.settings.strategy.analysis_interval_minutes

    def _cutoff(self, reference: datetime | None = None) -> datetime:
        """Bars at or after the forming bucket are never imported."""
        moment = require_aware(reference) if reference is not None else now_ist()
        return floor_to_interval(moment, self._interval())

    def load_historical(self, instrument_key: str, unit: str, interval: int,
                        today: date, lookback_days: int) -> list[Candle]:
        from_date = date.fromordinal(today.toordinal() - lookback_days)
        rows = self.client.historical_candles(instrument_key, unit, interval,
                                             today, from_date)
        # NSE indices publish no traded volume, so it is not read as real.
        has_volume = not instrument_key.startswith("NSE_INDEX")
        return candles_from_rows(instrument_key, interval, rows, has_volume=has_volume)

    def load_intraday(self, instrument_key: str, unit: str,
                      interval: int) -> list[Candle]:
        rows = self.client.intraday_candles(instrument_key, unit, interval)
        has_volume = not instrument_key.startswith("NSE_INDEX")
        candles = candles_from_rows(instrument_key, interval, rows, has_volume=has_volume)
        # The last intraday bar is the one still forming. Drop it.
        return candles[:-1] if candles else []

    def warm_up(self, instrument_key: str | None = None,
                reference: datetime | None = None) -> WarmupResult:
        """Load enough closed candles to bring every indicator to READY."""
        key = instrument_key or self.settings.instruments.underlying_key
        interval = self._interval()
        required = self.settings.strategy.warmup_candles_needed()
        cutoff = self._cutoff(reference)
        today = cutoff.date()

        sources: list[str] = []
        analysis: dict[datetime, Candle] = {}
        minute: dict[datetime, Candle] = {}
        error = ""
        lookback = _LOOKBACK_DAYS

        while True:
            try:
                bars = self.load_historical(key, "minutes", interval, today, lookback)
                sources.append(f"historical {lookback}d")
            except BrokerError as failure:
                error = str(failure)
                LOGGER.warning("Historical warm-up failed: %s", failure)
                bars = []
            for candle in bars:
                if candle.start < cutoff:
                    analysis[candle.start] = candle
            if len(analysis) >= required or lookback >= _MAX_LOOKBACK_DAYS or not bars:
                break
            lookback = min(lookback * 2, _MAX_LOOKBACK_DAYS)

        # Today's bars may not be in the historical response yet, so top up.
        try:
            for candle in self.load_intraday(key, "minutes", interval):
                if candle.start < cutoff:
                    analysis[candle.start] = candle
            sources.append("intraday")
        except BrokerError as failure:
            error = error or str(failure)
            LOGGER.warning("Intraday warm-up failed: %s", failure)

        try:
            for candle in self.load_intraday(key, "minutes", 1):
                if candle.start < require_aware(reference or now_ist()):
                    minute[candle.start] = candle
            sources.append("intraday 1m")
        except BrokerError as failure:
            LOGGER.warning("One-minute warm-up failed: %s", failure)

        ordered = [analysis[start] for start in sorted(analysis)]
        ordered_minute = [minute[start] for start in sorted(minute)]
        ready = len(ordered) >= required

        if ready:
            LOGGER.info("Warm-up complete: %d %dm candles (need %d)",
                        len(ordered), interval, required)
        else:
            LOGGER.warning("Warm-up incomplete: %d of %d %dm candles",
                           len(ordered), required, interval)

        return WarmupResult(
            analysis_candles=ordered, minute_candles=ordered_minute,
            ready=ready, required=required, loaded=len(ordered),
            sources=tuple(sources), error=error,
        )

    def load_vix_daily_closes(self, reference: datetime | None = None,
                              sessions: int = 252) -> list[float]:
        """Up to `sessions` prior daily India VIX closes, oldest first.

        Today's bar is excluded: it is still forming and would rank today's VIX
        partly against itself. An empty list means unavailable, never zeros.
        """
        key = self.settings.instruments.vix_key
        today = self._cutoff(reference).date()
        try:
            rows = self.client.historical_candles(
                key, "days", 1, today, date.fromordinal(today.toordinal() - 400))
        except BrokerError as failure:
            LOGGER.warning("Could not load daily India VIX history: %s", failure)
            return []
        bars = candles_from_rows(key, 24 * 60, rows, has_volume=False)
        closes = [bar.close for bar in sorted(bars, key=lambda bar: bar.start)
                  if bar.start.date() < today and bar.close > 0]
        return closes[-sessions:]

    def load_vix_history(self, reference: datetime | None = None) -> list[Candle]:
        """India VIX bars, used for the previous close and short-term change."""
        key = self.settings.instruments.vix_key
        cutoff = self._cutoff(reference)
        try:
            bars = self.load_historical(key, "minutes", self._interval(),
                                        cutoff.date(), 5)
        except BrokerError as failure:
            LOGGER.warning("Could not load India VIX history: %s", failure)
            return []
        return [candle for candle in bars if candle.start < cutoff]
