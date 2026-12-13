"""Observation and input types for the Market Evidence Layer.

Every observation carries its own status so a missing input can never be read as
a zero. Statuses:

  AVAILABLE    computed from inputs that were present and fresh
  MISSING      input absent, or not enough history yet (`reason` says which)
  STALE        input present but older than its freshness limit
  INVALID      input present but unusable (non-finite, negative price, crossed quote)
  UNSUPPORTED  the feed cannot provide this measure (never faked)
"""

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

AVAILABLE, MISSING, STALE, INVALID, UNSUPPORTED = "AVAILABLE", "MISSING", "STALE", "INVALID", "UNSUPPORTED"


@dataclass(frozen=True)
class Obs:
    value: Any = None
    status: str = MISSING
    source: str = ""
    as_of: str | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == AVAILABLE

    def as_dict(self) -> dict:
        out = {"value": _plain(self.value), "status": self.status}
        if self.source:
            out["source"] = self.source
        if self.as_of:
            out["as_of"] = self.as_of
        if self.reason:
            out["reason"] = self.reason
        return out


def ok(value, source="", as_of=None) -> Obs:
    """AVAILABLE when the value is a finite number (or a non-numeric label); else INVALID."""
    if isinstance(value, float) and not math.isfinite(value):
        return Obs(None, INVALID, source, as_of, "non-finite")
    return Obs(value, AVAILABLE, source, as_of)


def missing(reason, source="") -> Obs:
    return Obs(None, MISSING, source, None, reason)


def stale(reason, source="", as_of=None) -> Obs:
    return Obs(None, STALE, source, as_of, reason)


def invalid(reason, source="") -> Obs:
    return Obs(None, INVALID, source, None, reason)


def unsupported(reason, source="") -> Obs:
    return Obs(None, UNSUPPORTED, source, None, reason)


def finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def price(value) -> bool:
    return finite(value) and value > 0


def ratio(numerator, denominator, floor=1e-9):
    """numerator / denominator, or None when either is unusable or |denominator| <= floor."""
    if not finite(numerator) or not finite(denominator) or abs(denominator) <= floor:
        return None
    return numerator / denominator


def _plain(value):
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def group(items: dict[str, Obs]) -> dict:
    return {name: obs.as_dict() for name, obs in items.items()}


@dataclass(frozen=True)
class Bar:
    """A completed 5-minute bar (copied out of the engine's Candle objects)."""

    start: datetime
    open: float
    high: float
    low: float
    close: float

    @property
    def valid(self) -> bool:
        return (all(price(v) for v in (self.open, self.high, self.low, self.close))
                and self.low <= min(self.open, self.close) and self.high >= max(self.open, self.close))


@dataclass(frozen=True)
class MarketEvidenceInput:
    """One immutable snapshot per completed engine cycle, built on the engine thread.

    Holds copies or frozen objects only, so the worker thread can never observe a
    later mutation. Futures/order-flow frames are read by the worker from the
    recorder's tick file, cut off at `cycle_timestamp` (no look-ahead)."""

    session_date: str
    cycle_timestamp: datetime            # instant the engine observed this cycle
    candle_start: datetime               # start of the completed 5-minute bar
    spot: float | None
    bars: tuple[Bar, ...]                # completed 5m bars, oldest first (several sessions)
    chain: Any = None                    # frozen OptionChainSnapshot or None
    chain_stale_seconds: int = 120
    option_metrics: Any = None           # frozen OptionMetrics or None
    vix: float | None = None             # None when the engine judged it stale or absent
    vix_percentile: float | None = None  # 0-100 vs daily closes (existing engine input)
    vix_history_days: int = 0
    futures_key: str | None = None       # recorder's front-month future; None = no recorder
    existing_candidate: str = "NO_TRADE"
    existing_filtered_candidate: str | None = None
    existing_score_bull: float | None = None
    existing_score_bear: float | None = None
    existing_decision: str = ""
    existing_entry_taken: bool = False
    paper_trade_id: str | None = None
    engine_version: str = ""
    health_may_signal: bool = True
    notes: tuple[str, ...] = field(default_factory=tuple)
