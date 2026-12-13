"""Versioned research-side chart feature contracts and confirmed swing events.

This module does not create trading signals or modify production decisions. The
swing adapter delegates pivot geometry to the existing application detector and
adds causal confirmation/availability timestamps plus explicit input quality.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Sequence

from app.indicators.structure import find_swings
from app.market_data.models import Candle
from app.utils.time_utils import regular_session_interval, require_aware


DETECTOR_NAME = "confirmed_swing_adapter"
DETECTOR_VERSION = "1.0.0"


class DataQuality(StrEnum):
    GOOD = "GOOD"
    WARN = "WARN"
    INCOMPLETE = "INCOMPLETE"
    BLOCKED = "BLOCKED"
    UNAVAILABLE = "UNAVAILABLE"


class EvidenceState(StrEnum):
    NEUTRAL = "NEUTRAL"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    SUPPORTIVE = "SUPPORTIVE"
    CONFLICTED = "CONFLICTED"


@dataclass(frozen=True)
class PriceLevel:
    name: str
    price: float


@dataclass(frozen=True)
class AnchorPoint:
    timestamp: datetime
    price: float
    role: str


@dataclass(frozen=True)
class FeatureRecord:
    instrument: str
    timeframe: str
    source_data_id: str
    observation_timestamp: datetime
    confirmation_timestamp: datetime
    earliest_available_timestamp: datetime
    detector_name: str
    detector_version: str
    configuration_fingerprint: str
    parameters: tuple[tuple[str, str | int | float | bool | None], ...] = ()
    price_levels: tuple[PriceLevel, ...] = ()
    direction: int | None = None
    invalidation_rules: tuple[str, ...] = ()
    data_quality: DataQuality = DataQuality.GOOD
    supporting_evidence: tuple[str, ...] = ()
    conflicting_evidence: tuple[str, ...] = ()
    higher_timeframe_availability: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.instrument or not self.timeframe or not self.source_data_id:
            raise ValueError("instrument, timeframe and source_data_id are required")
        if not self.detector_name or not self.detector_version:
            raise ValueError("detector name and version are required")
        if len(self.configuration_fingerprint) != 64:
            raise ValueError("configuration_fingerprint must be a SHA-256 hex digest")
        observation = require_aware(self.observation_timestamp)
        confirmation = require_aware(self.confirmation_timestamp)
        available = require_aware(self.earliest_available_timestamp)
        if confirmation < observation or available < confirmation:
            raise ValueError("timestamps must satisfy observation <= confirmation <= availability")
        if self.direction not in (None, -1, 1):
            raise ValueError("direction must be -1, 1 or None")

    def available_at(self, as_of: datetime) -> bool:
        return (require_aware(as_of) >= require_aware(self.earliest_available_timestamp)
                and self.data_quality not in (DataQuality.BLOCKED, DataQuality.UNAVAILABLE))


@dataclass(frozen=True)
class MarketStructureEvent(FeatureRecord):
    event_type: str = ""
    pivot_timestamp: datetime | None = None


@dataclass(frozen=True)
class ChartPatternEvent(FeatureRecord):
    pattern: str = ""
    anchors: tuple[AnchorPoint, ...] = ()

    def confirmed_at(self, as_of: datetime) -> bool:
        return self.available_at(as_of) and require_aware(as_of) >= require_aware(
            self.confirmation_timestamp)


@dataclass(frozen=True)
class IndicatorObservation(FeatureRecord):
    indicator: str = ""
    value: float | None = None
    period: int | None = None
    source_definition: str = ""


@dataclass(frozen=True)
class LiquidityZone(FeatureRecord):
    zone_type: str = ""
    lower_price: float = 0.0
    upper_price: float = 0.0

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.lower_price > self.upper_price:
            raise ValueError("lower_price cannot exceed upper_price")


@dataclass(frozen=True)
class SupportResistanceLevel(FeatureRecord):
    level_type: str = ""
    price: float = 0.0
    touches: int = 0


@dataclass(frozen=True)
class DrawingOverlay(FeatureRecord):
    overlay_type: str = ""
    anchors: tuple[AnchorPoint, ...] = ()
    lower_price: float | None = None
    upper_price: float | None = None
    label: str = ""


@dataclass(frozen=True)
class TimeframeSummary:
    timeframe: str
    as_of: datetime
    data_quality: DataQuality
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class MultiTimeframeContext(FeatureRecord):
    timeframes: tuple[TimeframeSummary, ...] = ()


@dataclass(frozen=True)
class EvidenceReport:
    state: EvidenceState
    focal_direction: int | None
    supporting: tuple[str, ...]
    opposing: tuple[str, ...]
    unavailable: tuple[str, ...]


@dataclass(frozen=True)
class ChartAnalysisSnapshot(FeatureRecord):
    structure_events: tuple[MarketStructureEvent, ...] = ()
    pattern_events: tuple[ChartPatternEvent, ...] = ()
    indicators: tuple[IndicatorObservation, ...] = ()
    liquidity_zones: tuple[LiquidityZone, ...] = ()
    support_resistance: tuple[SupportResistanceLevel, ...] = ()
    overlays: tuple[DrawingOverlay, ...] = ()
    multi_timeframe: tuple[MultiTimeframeContext, ...] = ()
    evidence: EvidenceReport | None = None


@dataclass(frozen=True)
class SwingBuildResult:
    events: tuple[MarketStructureEvent, ...]
    data_quality: DataQuality
    quality_notes: tuple[str, ...]
    as_of: datetime


def configuration_fingerprint(configuration: object) -> str:
    """Return a stable SHA-256 fingerprint for JSON-compatible configuration."""
    payload = json.dumps(configuration, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _valid_ohlc(candle: Candle) -> bool:
    values = (candle.open, candle.high, candle.low, candle.close)
    return (all(value == value and abs(value) != float("inf") for value in values)
            and candle.low <= min(candle.open, candle.close)
            and candle.high >= max(candle.open, candle.close)
            and candle.low <= candle.high)


def _segments(candles: Sequence[Candle]) -> tuple[list[list[Candle]], bool]:
    """Split valid chronologically ordered bars at session boundaries and gaps."""
    segments: list[list[Candle]] = []
    has_gap = False
    for candle in candles:
        if not segments:
            segments.append([candle])
            continue
        previous = segments[-1][-1]
        same_session = require_aware(previous.start).date() == require_aware(candle.start).date()
        expected = previous.start + timedelta(minutes=previous.interval_minutes)
        if same_session and candle.start != expected:
            has_gap = True
            segments.append([candle])
        elif not same_session:
            segments.append([candle])
        else:
            segments[-1].append(candle)
    return segments, has_gap


def build_confirmed_swings(
    candles: Sequence[Candle],
    *,
    source_data_id: str,
    as_of: datetime,
    lookback: int = 2,
    min_distance: float = 0.0,
) -> SwingBuildResult:
    """Build causal swing high/low events from closed, contiguous candle runs.

    The pivot bar is the observation timestamp. Confirmation and earliest
    availability are the close time of the final right-hand confirmation bar.
    Gaps split the input into independent runs so no pivot window crosses one.
    Duplicate/out-of-order eligible inputs fail closed rather than being sorted
    or silently deduplicated. Only regular-session bars are accepted.
    """
    as_of = require_aware(as_of)
    if lookback < 1 or min_distance < 0:
        raise ValueError("lookback must be positive and min_distance non-negative")
    eligible: list[Candle] = []
    for candle in candles:
        if not candle.closed:
            continue
        try:
            start = require_aware(candle.start)
        except ValueError:
            return SwingBuildResult((), DataQuality.BLOCKED,
                                    ("naive or invalid candle timestamp",), as_of)
        if start + timedelta(minutes=candle.interval_minutes) <= as_of:
            eligible.append(candle)
    if not eligible:
        return SwingBuildResult((), DataQuality.UNAVAILABLE, ("no closed bars available",), as_of)

    instrument = eligible[0].instrument_key
    interval = eligible[0].interval_minutes
    previous_start: datetime | None = None
    for candle in eligible:
        start = require_aware(candle.start)
        if candle.instrument_key != instrument or candle.interval_minutes != interval:
            return SwingBuildResult((), DataQuality.BLOCKED,
                                    ("mixed instruments or intervals",), as_of)
        if previous_start is not None and start <= previous_start:
            return SwingBuildResult((), DataQuality.BLOCKED,
                                    ("duplicate or out-of-order timestamps",), as_of)
        if not _valid_ohlc(candle):
            return SwingBuildResult((), DataQuality.BLOCKED,
                                    ("invalid OHLC values",), as_of)
        if not regular_session_interval(start, interval):
            return SwingBuildResult((), DataQuality.BLOCKED,
                                    ("bar outside supported regular session",), as_of)
        if start.weekday() >= 5:
            return SwingBuildResult((), DataQuality.BLOCKED,
                                    ("weekend/special session calendar is unsupported",), as_of)
        previous_start = start

    segments, has_gap = _segments(eligible)
    quality = DataQuality.INCOMPLETE if has_gap else DataQuality.GOOD
    notes = ("same-session missing bars split pivot windows",) if has_gap else ()
    fingerprint = configuration_fingerprint({"lookback": lookback,
                                             "min_distance": min_distance,
                                             "interval_minutes": interval,
                                             "detector_version": DETECTOR_VERSION})
    events: list[MarketStructureEvent] = []
    for segment in segments:
        highs, lows = find_swings(segment, lookback, min_distance)
        indexed = [(swing.timestamp, swing.price, swing.is_high) for swing in (*highs, *lows)]
        index_by_time = {bar.start: index for index, bar in enumerate(segment)}
        for pivot_time, price, is_high in sorted(indexed):
            pivot_index = index_by_time[pivot_time]
            confirmation_bar = segment[pivot_index + lookback]
            confirmed_at = confirmation_bar.start + timedelta(minutes=interval)
            event_type = "SWING_HIGH" if is_high else "SWING_LOW"
            events.append(MarketStructureEvent(
                instrument=instrument,
                timeframe=f"{interval}m",
                source_data_id=source_data_id,
                observation_timestamp=pivot_time + timedelta(minutes=interval),
                confirmation_timestamp=confirmed_at,
                earliest_available_timestamp=confirmed_at,
                detector_name=DETECTOR_NAME,
                detector_version=DETECTOR_VERSION,
                configuration_fingerprint=fingerprint,
                parameters=(("lookback", lookback), ("min_distance", min_distance)),
                price_levels=(PriceLevel(event_type, price),),
                direction=None,
                invalidation_rules=("superseded by a later confirmed same-type swing",),
                # The pivot window is complete within this gap-delimited segment.
                # Aggregate gaps remain on SwingBuildResult, not historical events.
                data_quality=DataQuality.GOOD,
                event_type=event_type,
                pivot_timestamp=pivot_time,
            ))

    events.sort(key=lambda item: (item.confirmation_timestamp, item.pivot_timestamp or item.observation_timestamp))
    return SwingBuildResult(tuple(events), quality, notes, as_of)


def evaluate_confluence(
    records: Sequence[FeatureRecord], *, focal_direction: int | None, as_of: datetime,
) -> EvidenceReport:
    """Group available signed evidence without weights, scores or probabilities."""
    if focal_direction not in (None, -1, 1):
        raise ValueError("focal_direction must be -1, 1 or None")
    available: list[FeatureRecord] = []
    unavailable: list[str] = []
    for record in records:
        label = record.detector_name
        if record.direction is None or not record.available_at(as_of):
            unavailable.append(label)
        else:
            available.append(record)
    supporting: list[str] = []
    opposing: list[str] = []
    if focal_direction is not None:
        for record in available:
            label = record.detector_name
            (supporting if record.direction == focal_direction else opposing).append(label)
    if not available:
        state = EvidenceState.INSUFFICIENT_DATA
    elif focal_direction is None:
        state = EvidenceState.NEUTRAL
    elif supporting and opposing:
        state = EvidenceState.CONFLICTED
    elif supporting:
        state = EvidenceState.SUPPORTIVE
    elif opposing:
        state = EvidenceState.CONFLICTED
    else:
        state = EvidenceState.NEUTRAL
    return EvidenceReport(state, focal_direction, tuple(supporting), tuple(opposing),
                          tuple(unavailable))
