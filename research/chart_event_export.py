"""Bounded, read-only chart-event outcomes for later research (not a strategy evaluator)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence

from app.market_data.models import Candle
from app.utils.time_utils import regular_session_interval, require_aware
from research.chart_research_adapter import ResearchChartEvent


EXPORT_VERSION = "chart-event-outcomes/1.0.0"


@dataclass(frozen=True)
class PreregisteredBarrier:
    target_price: float
    stop_price: float
    protocol_id: str


@dataclass(frozen=True)
class VerifiedOptionQuotePair:
    event_id: str
    horizon_minutes: int
    instrument_key: str
    entry_timestamp: datetime
    entry_ask: float
    entry_age_seconds: float
    exit_timestamp: datetime
    exit_bid: float
    exit_age_seconds: float
    max_quote_age_seconds: float
    coverage_status: str
    quote_source_id: str


@dataclass(frozen=True)
class ChartEventOutcome:
    event_id: str
    snapshot_id: str
    event_type: str
    event_version: str
    instrument: str
    timeframe: str
    origin_timestamp: datetime
    confirmation_timestamp: datetime
    availability_timestamp: datetime
    direction: int | None
    regime_context: str | None
    feature_fingerprint: str
    evidence_provenance: tuple[tuple[str, str], ...]
    quality_flags: tuple[str, ...]
    horizon_minutes: int
    outcome_status: str
    reference_price: float | None
    future_close: float | None
    underlying_close_move: float | None
    maximum_favorable_excursion: float | None
    maximum_adverse_excursion: float | None
    excursion_unit: str
    barrier_protocol_id: str | None = None
    target_before_stop: str | None = None
    option_coverage_status: str = "UNAVAILABLE"
    option_instrument_key: str | None = None
    option_gross_premium_change: float | None = None
    option_quote_source_id: str | None = None


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                   allow_nan=False, default=str).encode("utf-8")).hexdigest()


def _event_candles(event: ResearchChartEvent, candles: Sequence[Candle]) -> list[Candle]:
    interval = int(event.timeframe.removesuffix("m"))
    return [c for c in candles if c.instrument_key == event.instrument
            and c.interval_minutes == interval]


def _entry_bar(event: ResearchChartEvent, candles: Sequence[Candle]) -> tuple[int, Candle] | None:
    for index, candle in enumerate(candles):
        if (candle.closed and candle.start + timedelta(minutes=candle.interval_minutes)
                == event.availability_timestamp
                and regular_session_interval(candle.start, candle.interval_minutes)):
            return index, candle
    return None


def _future_path(candles: Sequence[Candle], entry_index: int, event: ResearchChartEvent,
                 horizon_minutes: int) -> tuple[str, list[Candle], Candle | None]:
    entry = candles[entry_index]
    horizon_end = event.availability_timestamp + timedelta(minutes=horizon_minutes)
    path = []
    expected_start = event.availability_timestamp
    for candle in candles[entry_index + 1:]:
        if candle.start.date() != event.availability_timestamp.date():
            break
        if not regular_session_interval(candle.start, candle.interval_minutes):
            return "UNSUPPORTED_SESSION", path, None
        if candle.start + timedelta(minutes=candle.interval_minutes) > horizon_end:
            break
        if candle.start != expected_start or not candle.closed:
            return "INCOMPLETE_PATH", path, None
        path.append(candle)
        expected_start = candle.start + timedelta(minutes=candle.interval_minutes)
    if not path:
        return "MISSING_FUTURE_BARS", path, None
    if expected_start != horizon_end:
        return "INCOMPLETE_PATH", path, None
    return "COMPLETE", path, path[-1]


def _barrier_label(path: Sequence[Candle], reference: float,
                   direction: int, barrier: PreregisteredBarrier) -> str:
    target = barrier.target_price
    stop = barrier.stop_price
    if direction > 0 and not stop < reference < target:
        raise ValueError("long barrier levels must satisfy stop < reference < target")
    if direction < 0 and not target < reference < stop:
        raise ValueError("short barrier levels must satisfy target < reference < stop")
    for candle in path:
        target_hit = candle.high >= target if direction > 0 else candle.low <= target
        stop_hit = candle.low <= stop if direction > 0 else candle.high >= stop
        if target_hit and stop_hit:
            return "STOP_FIRST_SAME_BAR"
        if stop_hit:
            return "STOP_FIRST"
        if target_hit:
            return "TARGET_FIRST"
    return "NEITHER_BY_HORIZON"


def export_chart_event_outcomes(
    events: Sequence[ResearchChartEvent],
    candles: Sequence[Candle],
    *,
    horizons_minutes: Sequence[int] = (5, 15, 30, 60),
    barriers: Mapping[str, PreregisteredBarrier] | None = None,
    option_quotes: Sequence[VerifiedOptionQuotePair] = (),
) -> tuple[ChartEventOutcome, ...]:
    """Join feature-time events to strictly later underlying bars and optional verified quotes.

    Outcomes are stored in a separate typed field from all feature fields. Missing
    future bars remain unscored. A barrier label is emitted only for an explicit
    externally preregistered level pair keyed by this event ID; ties are stop-first.
    Optional option data is accepted only as an explicit EXECUTABLE quote pair with
    both quotes within its caller-declared freshness cap; output is gross premium
    change, not net P&L or a profitability verdict.
    """
    if any(horizon <= 0 or horizon % 5 for horizon in horizons_minutes):
        raise ValueError("horizons must be positive multiples of five minutes")
    ordered = sorted(candles, key=lambda candle: candle.start)
    starts = [c.start for c in ordered]
    if len(starts) != len(set(starts)):
        raise ValueError("duplicate candle timestamps are not exportable")
    if any(a.start >= b.start for a, b in zip(ordered, ordered[1:])):
        raise ValueError("candles must be strictly ordered")
    barriers = barriers or {}
    quotes_by_key = {(quote.event_id, quote.horizon_minutes): quote for quote in option_quotes}
    if len(quotes_by_key) != len(option_quotes):
        raise ValueError("duplicate event/horizon option quote pairs")
    output = []
    for event in events:
        event_candles = _event_candles(event, ordered)
        matched = _entry_bar(event, event_candles)
        for horizon in horizons_minutes:
            base = dict(
                event_id=event.event_id, snapshot_id=event.snapshot_id,
                event_type=event.event_type, event_version=event.feature_version,
                instrument=event.instrument, timeframe=event.timeframe,
                origin_timestamp=event.origin_timestamp,
                confirmation_timestamp=event.confirmation_timestamp,
                availability_timestamp=event.availability_timestamp,
                direction=event.direction,
                regime_context=event.regime_context,
                feature_fingerprint=_hash({"event_id": event.event_id,
                                           "version": event.feature_version,
                                           "provenance": event.evidence_provenance}),
                evidence_provenance=event.evidence_provenance,
                quality_flags=event.quality_flags, horizon_minutes=horizon,
                reference_price=None, future_close=None, underlying_close_move=None,
                maximum_favorable_excursion=None, maximum_adverse_excursion=None,
                excursion_unit="index_points", barrier_protocol_id=None,
                target_before_stop=None, option_coverage_status="UNAVAILABLE",
                option_instrument_key=None, option_gross_premium_change=None,
                option_quote_source_id=None,
            )
            if matched is None:
                output.append(ChartEventOutcome(**base, outcome_status="MISSING_REFERENCE_BAR"))
                continue
            entry_index, entry_bar = matched
            status, path, final_bar = _future_path(event_candles, entry_index, event, horizon)
            reference = entry_bar.close
            barrier = barriers.get(event.event_id)
            barrier_result = None
            if barrier is not None and event.direction in (-1, 1) and path:
                barrier_result = _barrier_label(path, reference, event.direction, barrier)
            quote = quotes_by_key.get((event.event_id, horizon))
            option_status = "UNAVAILABLE"
            option_change = option_instrument = option_source = None
            if quote is not None:
                entry_quote_time = require_aware(quote.entry_timestamp)
                exit_quote_time = require_aware(quote.exit_timestamp)
                expected_exit = event.availability_timestamp + timedelta(minutes=horizon)
                if (quote.coverage_status != "EXECUTABLE" or quote.entry_ask <= 0 or quote.exit_bid <= 0
                        or quote.entry_age_seconds < 0 or quote.exit_age_seconds < 0
                    or quote.max_quote_age_seconds <= 0
                        or quote.entry_age_seconds > quote.max_quote_age_seconds
                        or quote.exit_age_seconds > quote.max_quote_age_seconds
                    or entry_quote_time < event.availability_timestamp
                    or exit_quote_time != expected_exit
                    or exit_quote_time < entry_quote_time):
                    option_status = "REJECTED_QUOTE_PAIR"
                else:
                    option_status = "EXECUTABLE_QUOTES_GROSS_ONLY"
                    option_change = quote.exit_bid - quote.entry_ask
                    option_instrument = quote.instrument_key
                    option_source = quote.quote_source_id
            if final_bar is None:
                row = {**base, "outcome_status": status, "reference_price": reference,
                       "barrier_protocol_id": barrier.protocol_id if barrier and barrier_result else None,
                       "target_before_stop": barrier_result,
                       "option_coverage_status": option_status,
                       "option_instrument_key": option_instrument,
                       "option_gross_premium_change": option_change,
                       "option_quote_source_id": option_source}
                output.append(ChartEventOutcome(**row))
                continue
            signed = event.direction or 0
            future_close = final_bar.close
            high_excursion = max(c.high - reference for c in path)
            low_excursion = min(c.low - reference for c in path)
            if signed > 0:
                favorable = max(0.0, high_excursion)
                adverse = min(0.0, low_excursion)
            elif signed < 0:
                favorable = max(0.0, -low_excursion)
                adverse = min(0.0, -high_excursion)
            else:
                favorable = max(0.0, high_excursion)
                adverse = min(0.0, low_excursion)
            row = {**base, "outcome_status": "COMPLETE", "reference_price": reference,
                   "future_close": future_close,
                   "underlying_close_move": future_close - reference,
                   "maximum_favorable_excursion": favorable,
                   "maximum_adverse_excursion": adverse,
                   "barrier_protocol_id": barrier.protocol_id if barrier and barrier_result else None,
                   "target_before_stop": barrier_result,
                   "option_coverage_status": option_status,
                   "option_instrument_key": option_instrument,
                   "option_gross_premium_change": option_change,
                   "option_quote_source_id": option_source}
            output.append(ChartEventOutcome(**row))
    return tuple(output)


def write_event_outcomes(path: str | Path, rows: Sequence[ChartEventOutcome]) -> Path:
    """Write a new JSON artifact exclusively; never overwrite a prior export."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"export_version": EXPORT_VERSION, "rows": [asdict(row) for row in rows]},
                         sort_keys=True, indent=2, default=str, allow_nan=False)
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(payload + "\n")
    return target
