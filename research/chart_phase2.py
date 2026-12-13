"""Deterministic Phase 2 chart structure and automatic drawing adapters.

Research-only. Existing confirmed swings, chart-context detectors, technical
levels and MTF resampling are reused; this module creates no trading signals.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from statistics import median
from typing import Sequence

from app.analysis.chart_context import analyze as analyze_chart_context
from app.config.settings import StrategyConfig
from app.indicators.technical import opening_range, previous_day_levels
from app.market_data.models import Candle
from app.utils.time_utils import require_aware
from research.chart_intelligence import (
    AnchorPoint,
    ChartPatternEvent,
    DataQuality,
    DrawingOverlay,
    MarketStructureEvent,
    PriceLevel,
    SupportResistanceLevel,
    SwingBuildResult,
    configuration_fingerprint,
    build_confirmed_swings,
)
from research.decision.mtf import closed_bars


ALGORITHM = "structure-patterns"
VERSION = "1.0.0"


@dataclass(frozen=True)
class Phase2Result:
    events: tuple[MarketStructureEvent | ChartPatternEvent, ...]
    overlays: tuple[DrawingOverlay, ...]
    swing_quality: DataQuality
    quality_notes: tuple[str, ...]


@dataclass(frozen=True)
class DetectorConfig:
    equal_tolerance: float = 5.0
    min_separation_bars: int = 5
    range_bars: int = 12
    compression_ratio: float = 0.70
    expansion_multiple: float = 1.50
    retest_bars: int = 3
    retest_tolerance: float = 5.0
    flag_impulse_bars: int = 6
    flag_min_atr: float = 2.0
    flag_max_retracement: float = 0.50
    flag_max_bars: int = 10

    def __post_init__(self) -> None:
        if self.equal_tolerance <= 0 or self.retest_tolerance <= 0:
            raise ValueError("price tolerances must be positive")
        if self.min_separation_bars < 1 or self.range_bars < 2 or self.retest_bars < 1:
            raise ValueError("bar counts must be positive and bounded")
        if not 0 < self.compression_ratio < 1 or self.expansion_multiple <= 1:
            raise ValueError("compression/expansion ratios are invalid")
        if not 0 < self.flag_max_retracement <= 1 or self.flag_max_bars < 3:
            raise ValueError("flag constraints are invalid")


def _config_payload(config: DetectorConfig) -> dict:
    return {name: getattr(config, name) for name in config.__dataclass_fields__}


def _new_record(candles: Sequence[Candle], source_id: str, config: DetectorConfig,
                observation: datetime, confirmation: datetime, detector: str,
                event_type: str, direction: int | None, levels: tuple[PriceLevel, ...],
                *, anchors: tuple[AnchorPoint, ...] = (), pattern: bool = False,
                data_quality: DataQuality = DataQuality.GOOD,
                invalidation: tuple[str, ...] = ()):
    first = candles[0]
    stamp = confirmation
    common = dict(
        instrument=first.instrument_key,
        timeframe=f"{first.interval_minutes}m",
        source_data_id=source_id,
        observation_timestamp=observation,
        confirmation_timestamp=confirmation,
        earliest_available_timestamp=confirmation,
        detector_name=detector,
        detector_version=VERSION,
        configuration_fingerprint=configuration_fingerprint(_config_payload(config)),
        parameters=tuple(_config_payload(config).items()),
        price_levels=levels,
        direction=direction,
        invalidation_rules=invalidation,
        data_quality=data_quality,
    )
    if pattern:
        return ChartPatternEvent(**common, pattern=event_type, anchors=anchors)
    return MarketStructureEvent(**common, event_type=event_type)


def _tr(candle: Candle, previous: Candle | None) -> float:
    if previous is None:
        return candle.high - candle.low
    return max(candle.high - candle.low, abs(candle.high - previous.close),
               abs(candle.low - previous.close))


def _bar_index(candles: Sequence[Candle]) -> dict[datetime, int]:
    return {candle.start: index for index, candle in enumerate(candles)}


def detect_structure_events(
    candles: Sequence[Candle], swings: SwingBuildResult, *, source_data_id: str,
    as_of: datetime, config: DetectorConfig = DetectorConfig(),
) -> tuple[MarketStructureEvent | ChartPatternEvent, ...]:
    """Emit immutable confirmed structure, level, range, breakout and pattern events."""
    as_of = require_aware(as_of)
    bars = [c for c in candles if c.closed and
            require_aware(c.start) + timedelta(minutes=c.interval_minutes) <= as_of]
    if not bars or swings.data_quality in (DataQuality.BLOCKED, DataQuality.UNAVAILABLE):
        return ()
    if any(a.instrument_key != bars[0].instrument_key or a.interval_minutes != bars[0].interval_minutes
           for a in bars):
        return ()
    indexes = _bar_index(bars)
    segment_by_index: dict[int, int] = {}
    segment = 0
    for index, bar in enumerate(bars):
        if index and (bar.start.date() != bars[index - 1].start.date() or
                      bar.start - bars[index - 1].start != timedelta(minutes=bar.interval_minutes)):
            segment += 1
        segment_by_index[index] = segment
    segment_by_pivot = {event.pivot_timestamp: segment_by_index[index]
                        for event in swings.events
                        if event.pivot_timestamp in indexes
                        for index in (indexes[event.pivot_timestamp],)}
    confirmed_swings = [event for event in swings.events
                        if event.available_at(as_of) and event.pivot_timestamp in indexes]
    confirmed_swings.sort(key=lambda event: (event.confirmation_timestamp, event.pivot_timestamp))
    highs = [event for event in confirmed_swings if event.event_type == "SWING_HIGH"]
    lows = [event for event in confirmed_swings if event.event_type == "SWING_LOW"]
    events: list[MarketStructureEvent | ChartPatternEvent] = list(confirmed_swings)

    for group, prefix in ((highs, "HIGH"), (lows, "LOW")):
        for previous, current in zip(group, group[1:]):
            if segment_by_pivot[previous.pivot_timestamp] != segment_by_pivot[current.pivot_timestamp]:
                continue
            delta = current.price_levels[0].price - previous.price_levels[0].price
            if abs(delta) <= config.equal_tolerance:
                label = "EQUAL_" + prefix + "S"
                direction = None
            elif delta > 0:
                label, direction = (("HIGHER_HIGH", 1) if prefix == "HIGH"
                                    else ("HIGHER_LOW", 1))
            else:
                label, direction = (("LOWER_HIGH", -1) if prefix == "HIGH"
                                    else ("LOWER_LOW", -1))
            event = _new_record(bars, source_data_id, config,
                                current.observation_timestamp,
                                current.earliest_available_timestamp,
                                "swing_sequence", label, direction,
                                current.price_levels,
                                invalidation=("superseded by the next confirmed same-type swing",))
            events.append(event)

    # Structure state is evaluated from confirmed swing sequences available at each bar close.
    breakout_state: dict[float, tuple[int, int]] = {}
    compression_active = False
    current_segment = -1
    for index, candle in enumerate(bars):
        close_time = require_aware(candle.start) + timedelta(minutes=candle.interval_minutes)
        if close_time > as_of:
            continue
        if segment_by_index[index] != current_segment:
            current_segment = segment_by_index[index]
            compression_active = False
        known_highs = [s for s in highs if s.earliest_available_timestamp <= close_time
                   and segment_by_pivot[s.pivot_timestamp] == segment_by_index[index]]
        known_lows = [s for s in lows if s.earliest_available_timestamp <= close_time
                  and segment_by_pivot[s.pivot_timestamp] == segment_by_index[index]]
        if index and (candle.start.date() != bars[index - 1].start.date() or
                      candle.start - bars[index - 1].start != timedelta(minutes=candle.interval_minutes)):
            continue
        previous = bars[index - 1] if index else None

        if len(known_highs) >= 2 and len(known_lows) >= 2:
            high_delta = known_highs[-1].price_levels[0].price - known_highs[-2].price_levels[0].price
            low_delta = known_lows[-1].price_levels[0].price - known_lows[-2].price_levels[0].price
            high_window = (indexes[known_highs[-2].pivot_timestamp],
                           indexes[known_highs[-1].pivot_timestamp])
            low_window = (indexes[known_lows[-2].pivot_timestamp],
                          indexes[known_lows[-1].pivot_timestamp])
            overlapping = max(high_window[0], low_window[0]) <= min(high_window[1], low_window[1])
            trend = (1 if overlapping and high_delta > config.equal_tolerance
                     and low_delta > config.equal_tolerance else
                     -1 if overlapping and high_delta < -config.equal_tolerance
                     and low_delta < -config.equal_tolerance else 0)
        else:
            trend = 0

        prior_high = next((s for s in reversed(known_highs)
                           if indexes[s.pivot_timestamp] < index), None)
        prior_low = next((s for s in reversed(known_lows)
                          if indexes[s.pivot_timestamp] < index), None)
        candidates = []
        if prior_high:
            candidates.append((prior_high, "HIGH", 1))
        if prior_low:
            candidates.append((prior_low, "LOW", -1))
        for pivot, side, direction in candidates:
            level = pivot.price_levels[0].price
            crossed = candle.close > level if side == "HIGH" else candle.close < level
            crossed_before = previous is not None and (previous.close > level if side == "HIGH"
                                                        else previous.close < level)
            wick_cross = candle.high > level if side == "HIGH" else candle.low < level
            close_back = candle.close <= level if side == "HIGH" else candle.close >= level
            if crossed and not crossed_before:
                kind = "BOS" if trend == direction else "CHOCH" if trend == -direction else "BREAKOUT"
                events.append(_new_record(bars, source_data_id, config, close_time, close_time,
                                          "structure_break", kind, direction,
                                          (PriceLevel(f"broken_{side.lower()}", level),),
                                          invalidation=("close back across broken level",)))
                breakout_state[level] = (index, direction)
            elif wick_cross and close_back:
                prior_break = breakout_state.get(level)
                kind = ("FAILED_BREAKOUT" if prior_break and index - prior_break[0] <= config.retest_bars
                        else "REJECTION")
                events.append(_new_record(bars, source_data_id, config, close_time, close_time,
                                          "level_rejection", kind, -direction,
                                          (PriceLevel(f"rejected_{side.lower()}", level),)))
            if previous is not None and breakout_state.get(level):
                break_index, break_direction = breakout_state[level]
                elapsed = index - break_index
                touched = (candle.low <= level + config.retest_tolerance and
                           candle.high >= level - config.retest_tolerance)
                if 1 <= elapsed <= config.retest_bars and touched:
                    accepted = candle.close > level if break_direction > 0 else candle.close < level
                    retest_kind = "RETEST_ACCEPTED" if accepted else "RETEST_REJECTED"
                    events.append(_new_record(bars, source_data_id, config, close_time, close_time,
                                              "breakout_retest", retest_kind, break_direction,
                                              (PriceLevel("retest", level),)))
                    breakout_state.pop(level, None)

        # Equal swing candidates and S/R cluster events become available at the second pivot.
        for group, zone_name in ((known_highs, "EQUAL_HIGHS"), (known_lows, "EQUAL_LOWS")):
            if len(group) >= 2:
                first, second = group[-2:]
                first_i, second_i = indexes[first.pivot_timestamp], indexes[second.pivot_timestamp]
                if segment_by_pivot[first.pivot_timestamp] != segment_by_pivot[second.pivot_timestamp]:
                    continue
                p0, p1 = first.price_levels[0].price, second.price_levels[0].price
                if second_i - first_i >= config.min_separation_bars and abs(p1 - p0) <= config.equal_tolerance:
                    if second.earliest_available_timestamp == close_time:
                        low, high = sorted((p0, p1))
                        events.append(_new_record(bars, source_data_id, config,
                                                  second.observation_timestamp, close_time,
                                                  "equal_swing_liquidity", zone_name, None,
                                                  (PriceLevel("zone_low", low), PriceLevel("zone_high", high)),
                                                  invalidation=("close beyond the far edge",)))

        n = config.range_bars
        if index >= n:
            window = bars[index - n:index]
            if all(window[j].start.date() == candle.start.date() and
                   window[j + 1].start - window[j].start == timedelta(minutes=candle.interval_minutes)
                   for j in range(len(window) - 1)):
                hi, lo = max(b.high for b in window), min(b.low for b in window)
                prior_close = bars[index - 1].close if index else None
                if candle.close > hi and (prior_close is None or prior_close <= hi):
                    events.append(_new_record(bars, source_data_id, config, close_time,
                                              close_time, "range_breakout", "RANGE_BREAKOUT_UP", 1,
                                              (PriceLevel("range_high", hi),)))
                elif candle.close < lo and (prior_close is None or prior_close >= lo):
                    events.append(_new_record(bars, source_data_id, config, close_time,
                                              close_time, "range_breakout", "RANGE_BREAKOUT_DOWN", -1,
                                              (PriceLevel("range_low", lo),)))
                elif candle.high > hi and candle.close <= hi:
                    events.append(_new_record(bars, source_data_id, config, close_time,
                                              close_time, "range_rejection", "RANGE_REJECTION_UP", -1,
                                              (PriceLevel("range_high", hi),)))
                elif candle.low < lo and candle.close >= lo:
                    events.append(_new_record(bars, source_data_id, config, close_time,
                                              close_time, "range_rejection", "RANGE_REJECTION_DOWN", 1,
                                              (PriceLevel("range_low", lo),)))
                if index >= 2 * n:
                    combined = bars[index - 2 * n:index]
                    complete = all(
                        combined[j].start.date() == candle.start.date()
                        and combined[j + 1].start - combined[j].start == timedelta(minutes=candle.interval_minutes)
                        for j in range(len(combined) - 1))
                    if complete:
                        prior = combined[:n]
                        prior_hi, prior_lo = max(b.high for b in prior), min(b.low for b in prior)
                        is_compressed = ((hi - lo) <= config.compression_ratio * (prior_hi - prior_lo)
                                         and prior_hi > prior_lo)
                        if is_compressed and not compression_active:
                            events.append(_new_record(bars, source_data_id, config, window[0].start,
                                                      close_time, "range_state", "RANGE_COMPRESSION", None,
                                                      (PriceLevel("range_low", lo), PriceLevel("range_high", hi))))
                        compression_active = is_compressed
                    else:
                        compression_active = False
                else:
                    compression_active = False
                tr_start = index - 14
                tr_window = bars[tr_start:index] if tr_start >= 0 else []
                tr_contiguous = (len(tr_window) == 14 and all(
                    tr_window[j].start.date() == candle.start.date()
                    and tr_window[j + 1].start - tr_window[j].start == timedelta(minutes=candle.interval_minutes)
                    for j in range(len(tr_window) - 1)))
                tr_values = ([_tr(bar, tr_window[j - 1] if j else None)
                              for j, bar in enumerate(tr_window)] if tr_contiguous else [])
                current_tr = _tr(candle, previous)
                if len(tr_values) == 14 and current_tr >= config.expansion_multiple * median(tr_values):
                    if candle.close > hi or candle.close < lo:
                        direction = 1 if candle.close > hi else -1
                        events.append(_new_record(bars, source_data_id, config, close_time, close_time,
                                                  "range_expansion", "RANGE_EXPANSION", direction,
                                                  (PriceLevel("compression_low", lo), PriceLevel("compression_high", hi))))

    # Candidate patterns: double top/bottom and monotone converging triangle.
    for group, opposite, name, direction in ((highs, lows, "DOUBLE_TOP", -1),
                                              (lows, highs, "DOUBLE_BOTTOM", 1)):
        for first, second in zip(group, group[1:]):
            if segment_by_pivot[first.pivot_timestamp] != segment_by_pivot[second.pivot_timestamp]:
                continue
            i0, i1 = indexes[first.pivot_timestamp], indexes[second.pivot_timestamp]
            between = [pivot for pivot in opposite if i0 < indexes[pivot.pivot_timestamp] < i1
                       and segment_by_pivot[pivot.pivot_timestamp] == segment_by_pivot[first.pivot_timestamp]]
            if (i1 - i0 < config.min_separation_bars or not between or
                    abs(first.price_levels[0].price - second.price_levels[0].price) > config.equal_tolerance):
                continue
            neck = (min(p.price_levels[0].price for p in between) if direction < 0 else
                    max(p.price_levels[0].price for p in between))
            extreme = median((first.price_levels[0].price, second.price_levels[0].price))
            if abs(extreme - neck) < 2 * config.equal_tolerance:
                continue
            anchors = tuple(AnchorPoint(p.pivot_timestamp, p.price_levels[0].price, p.event_type)
                            for p in (first, between[0], second) if p.pivot_timestamp is not None)
            candidate = _new_record(bars, source_data_id, config,
                                    second.observation_timestamp,
                                    second.earliest_available_timestamp,
                                    "double_extreme", name + "_CANDIDATE", direction,
                                    (PriceLevel("neckline", neck), PriceLevel("extreme", extreme)),
                                    anchors=anchors, pattern=True,
                                    invalidation=("close beyond far extreme before neckline break",))
            events.append(candidate)
            for later in bars[i1 + 1:]:
                if segment_by_index[indexes[later.start]] != segment_by_pivot[first.pivot_timestamp]:
                    break
                close_time = later.start + timedelta(minutes=later.interval_minutes)
                if close_time > as_of:
                    break
                invalidated = (later.close > extreme + config.equal_tolerance if direction < 0
                               else later.close < extreme - config.equal_tolerance)
                confirmed = later.close < neck if direction < 0 else later.close > neck
                if invalidated or confirmed:
                    event_name = name + ("_INVALIDATED" if invalidated else "_CONFIRMED")
                    events.append(_new_record(
                        bars, source_data_id, config, candidate.observation_timestamp,
                        close_time, "double_extreme", event_name,
                        direction if confirmed else None, candidate.price_levels,
                        anchors=anchors, pattern=True,
                    ))
                    break

    h3: list[MarketStructureEvent] = []
    l3: list[MarketStructureEvent] = []
    if len(highs) >= 3 and len(lows) >= 3:
        h3, l3 = highs[-3:], lows[-3:]
        if (len({segment_by_pivot[e.pivot_timestamp] for e in (*h3, *l3)}) != 1):
            h3, l3 = [], []
    if len(h3) >= 3 and len(l3) >= 3:
        hp = [h.price_levels[0].price for h in h3]
        lp = [l.price_levels[0].price for l in l3]
        if (hp[0] - hp[1] > config.equal_tolerance and hp[1] - hp[2] > config.equal_tolerance
                and lp[1] - lp[0] > config.equal_tolerance and lp[2] - lp[1] > config.equal_tolerance
                and hp[0] - lp[0] > hp[2] - lp[2]):
            final = max((*h3, *l3), key=lambda e: e.earliest_available_timestamp)
            anchors = tuple(AnchorPoint(e.pivot_timestamp, e.price_levels[0].price, e.event_type)
                            for e in (*h3, *l3) if e.pivot_timestamp is not None)
            events.append(_new_record(bars, source_data_id, config, h3[0].observation_timestamp,
                                      final.earliest_available_timestamp, "triangle_geometry",
                                      "TRIANGLE_CANDIDATE", None,
                                      (PriceLevel("upper_bound", hp[-1]), PriceLevel("lower_bound", lp[-1])),
                                      anchors=anchors, pattern=True))
            for later in bars[indexes[final.pivot_timestamp] + 1:]:
                if segment_by_index[indexes[later.start]] != segment_by_pivot[final.pivot_timestamp]:
                    break
                close_time = later.start + timedelta(minutes=later.interval_minutes)
                if close_time > as_of:
                    break
                if later.close > hp[-1] or later.close < lp[-1]:
                    direction = 1 if later.close > hp[-1] else -1
                    events.append(_new_record(
                        bars, source_data_id, config, final.observation_timestamp, close_time,
                        "triangle_geometry", "TRIANGLE_BREAKOUT_UP" if direction > 0 else
                        "TRIANGLE_BREAKOUT_DOWN", direction,
                        (PriceLevel("upper_bound", hp[-1]), PriceLevel("lower_bound", lp[-1])),
                        anchors=anchors, pattern=True,
                    ))
                    break

    # Bounded flag candidate: 6-bar impulse followed by 3-10 counter-sloping bars.
    for end in range(config.flag_impulse_bars + 2, len(bars)):
        flag_count = min(config.flag_max_bars, end - config.flag_impulse_bars)
        if flag_count < 3:
            continue
        flag_start = end - flag_count + 1
        impulse_start = flag_start - config.flag_impulse_bars
        window = bars[impulse_start:end + 1]
        if any(c.start.date() != window[0].start.date() for c in window) or any(
                window[k + 1].start - window[k].start != timedelta(minutes=window[k].interval_minutes)
                for k in range(len(window) - 1)):
            continue
        baseline_bars = bars[impulse_start - 14:impulse_start] if impulse_start >= 14 else []
        baseline_contiguous = (len(baseline_bars) == 14 and all(
            bar.start.date() == bars[impulse_start].start.date()
            and baseline_bars[j + 1].start - bar.start == timedelta(minutes=bar.interval_minutes)
            for j, bar in enumerate(baseline_bars[:-1])))
        base_tr = (median([_tr(bar, baseline_bars[j - 1] if j else None)
                           for j, bar in enumerate(baseline_bars)])
                   if baseline_contiguous else None)
        if not base_tr:
            continue
        impulse = bars[flag_start - 1].close - bars[impulse_start].open
        if abs(impulse) < config.flag_min_atr * base_tr:
            continue
        flag_bars = bars[flag_start:end + 1]
        highs_flag = [b.high for b in flag_bars]
        lows_flag = [b.low for b in flag_bars]
        up_flag = impulse > 0 and highs_flag[-1] < highs_flag[0] and lows_flag[-1] < lows_flag[0]
        down_flag = impulse < 0 and highs_flag[-1] > highs_flag[0] and lows_flag[-1] > lows_flag[0]
        retrace = (max(b.high for b in flag_bars) - min(b.low for b in flag_bars)) / abs(impulse)
        if (up_flag or down_flag) and retrace <= config.flag_max_retracement:
            direction = 1 if up_flag else -1
            anchors = (AnchorPoint(bars[impulse_start].start, bars[impulse_start].open, "impulse_start"),
                       AnchorPoint(bars[flag_start].start, bars[flag_start].close, "flag_start"),
                       AnchorPoint(bars[end].start, bars[end].close, "flag_candidate"))
            events.append(_new_record(bars, source_data_id, config, bars[impulse_start].start,
                                      bars[end].start + timedelta(minutes=bars[end].interval_minutes),
                                      "flag_geometry", "BULL_FLAG_CANDIDATE" if up_flag else "BEAR_FLAG_CANDIDATE",
                                      direction, (), anchors=anchors, pattern=True))
            upper_bound, lower_bound = max(highs_flag), min(lows_flag)
            for later in bars[end + 1:end + 1 + config.flag_max_bars]:
                close_time = later.start + timedelta(minutes=later.interval_minutes)
                if later.start.date() != bars[end].start.date() or close_time > as_of:
                    break
                confirmed = later.close > upper_bound if direction > 0 else later.close < lower_bound
                invalidated = later.close < lower_bound if direction > 0 else later.close > upper_bound
                if confirmed or invalidated:
                    event_name = ("BULL_FLAG_" if direction > 0 else "BEAR_FLAG_") + (
                        "CONFIRMED" if confirmed else "INVALIDATED")
                    events.append(_new_record(
                        bars, source_data_id, config, bars[end].start + timedelta(minutes=bars[end].interval_minutes),
                        close_time, "flag_geometry", event_name,
                        direction if confirmed else None, (), anchors=anchors, pattern=True,
                    ))
                    break
            break

    # Suppress exact duplicate records produced by overlapping scan windows.
    unique: dict[tuple, MarketStructureEvent | ChartPatternEvent] = {}
    for event in events:
        key = (event.detector_name, getattr(event, "event_type", getattr(event, "pattern", "")),
               event.observation_timestamp, event.confirmation_timestamp,
               tuple((level.name, level.price) for level in event.price_levels))
        unique[key] = event
    mtf_cache: dict[datetime, dict[int, tuple[str, int]]] = {}
    enriched = []
    for event in unique.values():
        timestamp = event.confirmation_timestamp
        if timestamp not in mtf_cache:
            mtf_cache[timestamp] = timeframe_availability(candles, as_of=timestamp)
        availability = mtf_cache[timestamp]
        enriched.append(replace(event, higher_timeframe_availability=tuple(
            (f"{minutes}m", status) for minutes, (status, _) in sorted(availability.items()))))
    return tuple(sorted(enriched, key=lambda e: (e.confirmation_timestamp,
                                                  e.detector_name, e.observation_timestamp)))


def automatic_drawings(
    candles: Sequence[Candle], *, source_data_id: str, as_of: datetime,
    swing_result: SwingBuildResult, config: DetectorConfig = DetectorConfig(),
    opening_minutes: int = 15,
) -> tuple[DrawingOverlay, ...]:
    """Adapt confirmed events and existing OHLC detectors into reproducible overlays."""
    as_of = require_aware(as_of)
    bars = [c for c in candles if c.closed and
            require_aware(c.start) + timedelta(minutes=c.interval_minutes) <= as_of]
    if not bars or swing_result.data_quality in (DataQuality.BLOCKED, DataQuality.UNAVAILABLE):
        return ()
    events = detect_structure_events(bars, swing_result, source_data_id=source_data_id,
                                     as_of=as_of, config=config)
    overlays: list[DrawingOverlay] = []
    bar_index = _bar_index(bars)
    segment_for_bar: dict[int, int] = {}
    segment_number = 0
    for index, bar in enumerate(bars):
        if index and (bar.start.date() != bars[index - 1].start.date() or
                      bar.start - bars[index - 1].start != timedelta(minutes=bar.interval_minutes)):
            segment_number += 1
        segment_for_bar[index] = segment_number
    segment_for_time = {bar.start: segment_for_bar[index] for index, bar in enumerate(bars)}
    active_segment = segment_for_bar[len(bars) - 1]
    for event in events:
        if isinstance(event, ChartPatternEvent):
            layer = "pattern"
            anchors = event.anchors
            event_name = event.pattern
        else:
            is_equal_zone = event.detector_name == "equal_swing_liquidity"
            layer = ("liquidity" if is_equal_zone
                     else "structure")
            anchors = ()
            event_name = event.event_type
            if is_equal_zone and len(event.price_levels) >= 2:
                side = "SWING_HIGH" if event.event_type == "EQUAL_HIGHS" else "SWING_LOW"
                zone_low = event.price_levels[0].price
                zone_high = event.price_levels[1].price
                candidates = [s for s in swing_result.events if s.event_type == side
                              and s.available_at(as_of)
                              and zone_low <= s.price_levels[0].price <= zone_high]
                anchors = tuple(AnchorPoint(s.pivot_timestamp, s.price_levels[0].price, side)
                                for s in candidates[-2:] if s.pivot_timestamp is not None)
        if not anchors and event.price_levels:
            anchors = (AnchorPoint(event.observation_timestamp, event.price_levels[0].price,
                                   event_name),)
        overlays.append(DrawingOverlay(
            instrument=event.instrument, timeframe=event.timeframe,
            source_data_id=event.source_data_id,
            observation_timestamp=event.observation_timestamp,
            confirmation_timestamp=event.confirmation_timestamp,
            earliest_available_timestamp=event.earliest_available_timestamp,
            detector_name=event.detector_name, detector_version=event.detector_version,
            configuration_fingerprint=event.configuration_fingerprint,
            parameters=event.parameters, price_levels=event.price_levels,
            direction=event.direction, invalidation_rules=event.invalidation_rules,
            data_quality=event.data_quality, overlay_type=layer, anchors=anchors,
            lower_price=(event.price_levels[0].price if event.detector_name == "equal_swing_liquidity" else None),
            upper_price=(event.price_levels[1].price if event.detector_name == "equal_swing_liquidity"
                         and len(event.price_levels) >= 2 else None),
            label=event_name,
        ))

    swing_highs = [e for e in swing_result.events if e.event_type == "SWING_HIGH"
                   and e.available_at(as_of) and e.pivot_timestamp in segment_for_time
                   and segment_for_time[e.pivot_timestamp] == active_segment]
    swing_lows = [e for e in swing_result.events if e.event_type == "SWING_LOW"
                  and e.available_at(as_of) and e.pivot_timestamp in segment_for_time
                  and segment_for_time[e.pivot_timestamp] == active_segment]
    for group, label in ((swing_highs, "confirmed swing-high trendline"),
                         (swing_lows, "confirmed swing-low trendline")):
        if len(group) >= 2:
            anchors = tuple(AnchorPoint(e.pivot_timestamp, e.price_levels[0].price, e.event_type)
                            for e in group[-2:] if e.pivot_timestamp is not None)
            available = max(e.earliest_available_timestamp for e in group[-2:])
            overlays.append(DrawingOverlay(
                instrument=bars[0].instrument_key, timeframe=f"{bars[0].interval_minutes}m",
                source_data_id=source_data_id,
                observation_timestamp=min(anchor.timestamp for anchor in anchors),
                confirmation_timestamp=available, earliest_available_timestamp=available,
                detector_name="confirmed_trendline", detector_version=VERSION,
                configuration_fingerprint=configuration_fingerprint(_config_payload(config)),
                parameters=tuple(_config_payload(config).items()), anchors=anchors,
                overlay_type="structure", label=label,
            ))

    # Confirmed parallel channel from two highs and two lows with matching slopes.
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        upper, lower = swing_highs[-2:], swing_lows[-2:]
        up_span = bar_index[upper[1].pivot_timestamp] - bar_index[upper[0].pivot_timestamp]
        lo_span = bar_index[lower[1].pivot_timestamp] - bar_index[lower[0].pivot_timestamp]
        if up_span > 0 and lo_span > 0:
            up_slope = (upper[1].price_levels[0].price - upper[0].price_levels[0].price) / up_span
            lo_slope = (lower[1].price_levels[0].price - lower[0].price_levels[0].price) / lo_span
            if up_slope * lo_slope > 0 and abs(up_slope - lo_slope) <= config.equal_tolerance / max(up_span, lo_span):
                anchors = tuple(AnchorPoint(e.pivot_timestamp, e.price_levels[0].price, e.event_type)
                                for e in (*upper, *lower) if e.pivot_timestamp is not None)
                available = max(e.earliest_available_timestamp for e in (*upper, *lower))
                overlays.append(DrawingOverlay(
                    instrument=bars[0].instrument_key, timeframe=f"{bars[0].interval_minutes}m",
                    source_data_id=source_data_id,
                    observation_timestamp=min(anchor.timestamp for anchor in anchors),
                    confirmation_timestamp=available, earliest_available_timestamp=available,
                    detector_name="confirmed_channel", detector_version=VERSION,
                    configuration_fingerprint=configuration_fingerprint(_config_payload(config)),
                    parameters=tuple(_config_payload(config).items()), anchors=anchors,
                    overlay_type="structure", label="confirmed parallel channel",
                ))

    for group, level_type in ((swing_highs, "RESISTANCE"), (swing_lows, "SUPPORT")):
        clusters: list[list[MarketStructureEvent]] = []
        for swing in group:
            price = swing.price_levels[0].price
            cluster = next((items for items in clusters
                            if abs(price - median(item.price_levels[0].price for item in items))
                            <= config.equal_tolerance), None)
            if cluster is None:
                clusters.append([swing])
            else:
                cluster.append(swing)
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            prices = [item.price_levels[0].price for item in cluster]
            anchors = tuple(AnchorPoint(item.pivot_timestamp, item.price_levels[0].price,
                                        item.event_type)
                            for item in cluster if item.pivot_timestamp is not None)
            available = max(item.earliest_available_timestamp for item in cluster)
            overlays.append(DrawingOverlay(
                instrument=bars[0].instrument_key, timeframe=f"{bars[0].interval_minutes}m",
                source_data_id=source_data_id,
                observation_timestamp=cluster[0].observation_timestamp,
                confirmation_timestamp=available, earliest_available_timestamp=available,
                detector_name="confirmed_support_resistance", detector_version=VERSION,
                configuration_fingerprint=configuration_fingerprint(_config_payload(config)),
                parameters=tuple(_config_payload(config).items()),
                price_levels=(PriceLevel(level_type, median(prices)),),
                overlay_type="support_resistance", anchors=anchors,
                lower_price=min(prices), upper_price=max(prices), label=level_type.lower(),
            ))

    index = _bar_index(bars)
    for i, candle in enumerate(bars):
        close_time = candle.start + timedelta(minutes=candle.interval_minutes)
        if close_time > as_of:
            continue
        context = analyze_chart_context(bars[:i + 1], close_time)
        for sweep in context.get("liquidity_sweeps", ()):
            level = sweep["level"]
            overlays.append(_overlay(candle, source_data_id, close_time, config, "liquidity",
                                     "liquidity_sweep", sweep["side"],
                                     (PriceLevel(sweep["side"], level),), direction=None))
        for gap in context.get("fvg", ()):
            formed = datetime.fromisoformat(gap["formed_at"])
            if formed != candle.start:
                continue
            overlays.append(_overlay(candle, source_data_id, close_time, config, "liquidity",
                                     "fvg_ohlc_proxy", gap["side"], (),
                                     lower=gap["low"], upper=gap["high"],
                                     direction=1 if gap["side"] == "DEMAND" else -1,
                                     origin=formed))
        for zone in context.get("supply_demand", ()):
            confirmed = datetime.fromisoformat(zone["confirmed_at"])
            if confirmed != candle.start:
                continue
            overlays.append(_overlay(candle, source_data_id, close_time, config, "liquidity",
                                     "supply_demand_ohlc_hypothesis", zone["side"], (),
                                     lower=zone["low"], upper=zone["high"],
                                     direction=1 if zone["side"] == "DEMAND" else -1,
                                     origin=confirmed))
        fib = context.get("fibonacci")
        if fib and datetime.fromisoformat(fib["confirmed_at"]) == candle.start:
            for ratio, price in fib["retracements"].items():
                overlays.append(_overlay(candle, source_data_id, close_time, config, "liquidity",
                                         "fibonacci_retracement", str(ratio),
                                         (PriceLevel(f"fib_{ratio}", price),), origin=candle.start,
                                         anchor_level=False))
        day = candle.start.date()
        first_of_day = i == 0 or bars[i - 1].start.date() != day
        prior = [b for b in bars[:i + 1] if b.start.date() < day]
        if prior and first_of_day:
            ph, pl, _ = previous_day_levels(prior, day)
            for label, price in (("previous_day_high", ph), ("previous_day_low", pl)):
                if price is not None:
                    overlays.append(_overlay(candle, source_data_id, close_time, config,
                                             "support_resistance", label, label,
                                             (PriceLevel(label, price),), origin=prior[-1].start,
                                             anchor_level=False))
        opening_high, opening_low = opening_range(bars[:i + 1], day, opening_minutes)
        complete_at = datetime.combine(day, datetime.min.time(), tzinfo=candle.start.tzinfo) + timedelta(
            hours=9, minutes=15 + opening_minutes)
        if opening_high is not None and opening_low is not None and close_time == complete_at:
            for label, price in (("opening_range_high", opening_high), ("opening_range_low", opening_low)):
                overlays.append(_overlay(candle, source_data_id, close_time, config,
                                         "support_resistance", label, label,
                                         (PriceLevel(label, price),), origin=bars[0].start,
                                         anchor_level=False))

    enriched_overlays = []
    overlay_mtf_cache: dict[datetime, dict[int, tuple[str, int]]] = {}
    for overlay in overlays:
        timestamp = overlay.confirmation_timestamp
        if timestamp not in overlay_mtf_cache:
            overlay_mtf_cache[timestamp] = timeframe_availability(bars, as_of=timestamp)
        availability = overlay_mtf_cache[timestamp]
        enriched_overlays.append(replace(overlay, higher_timeframe_availability=tuple(
            (f"{minutes}m", status) for minutes, (status, _) in sorted(availability.items()))))
    return tuple(enriched_overlays)


def _overlay(candle: Candle, source_id: str, available: datetime, config: DetectorConfig,
             layer: str, detector: str, label: str, levels: tuple[PriceLevel, ...],
             *, lower: float | None = None, upper: float | None = None,
             direction: int | None = None, origin: datetime | None = None,
             anchor_level: bool = True) -> DrawingOverlay:
    stamp = require_aware(origin or candle.start)
    available = require_aware(available)
    anchor = (AnchorPoint(stamp, levels[0].price, label),) if levels and anchor_level else ()
    return DrawingOverlay(
        instrument=candle.instrument_key, timeframe=f"{candle.interval_minutes}m",
        source_data_id=source_id, observation_timestamp=stamp,
        confirmation_timestamp=available, earliest_available_timestamp=available,
        detector_name=detector, detector_version=VERSION,
        configuration_fingerprint=configuration_fingerprint(_config_payload(config)),
        parameters=tuple(_config_payload(config).items()), price_levels=levels,
        direction=direction,
        invalidation_rules=("source detector lifecycle; see detector definition",),
        overlay_type=layer, anchors=anchor, lower_price=lower, upper_price=upper, label=label,
    )


def timeframe_availability(candles: Sequence[Candle], *, as_of: datetime,
                           timeframes: Sequence[int] = (15, 30, 60)) -> dict[int, tuple[str, int]]:
    """Return MTF completeness status and available completed-bar count by timeframe."""
    as_of = require_aware(as_of)
    rows = [(c.start, c.open, c.high, c.low, c.close)
            for c in candles if c.closed and c.interval_minutes == 5
            and require_aware(c.start) + timedelta(minutes=5) <= as_of]
    starts = [row[0] for row in rows]
    if len(starts) != len(set(starts)) or starts != sorted(starts):
        return {minutes: ("BLOCKED_DUPLICATE_OR_UNORDERED", 0) for minutes in timeframes}
    available_starts = [start for start in starts if start + timedelta(minutes=5) <= as_of]
    latest_start = max(available_starts) if available_starts else None
    result = {}
    for minutes in timeframes:
        bars, excluded = closed_bars(rows, as_of, minutes)
        if latest_start is None:
            status = "UNAVAILABLE"
        else:
            session_open = latest_start.replace(hour=9, minute=15, second=0, microsecond=0)
            elapsed = int((latest_start - session_open).total_seconds() // 60)
            bucket_start = session_open + timedelta(minutes=(elapsed // minutes) * minutes)
            bucket_end = bucket_start + timedelta(minutes=minutes)
            expected = {bucket_start + timedelta(minutes=5 * offset)
                        for offset in range(minutes // 5)}
            observed = {start for start in available_starts if bucket_start <= start < bucket_end}
            if bucket_end > as_of:
                status = "FORMING"
            elif observed != expected:
                status = "MISSING_CONSTITUENTS"
            elif not bars or bars[-1].end < bucket_end:
                status = "UNAVAILABLE"
            else:
                status = "COMPLETE"
        result[minutes] = status, len(bars)
    return result


def analyze_chart(
    candles: Sequence[Candle], *, source_data_id: str, as_of: datetime,
    config: DetectorConfig = DetectorConfig(),
) -> Phase2Result:
    """Research interface joining reused confirmed swings, events and drawings."""
    swing_result = build_confirmed_swings(candles, source_data_id=source_data_id,
                                          as_of=as_of, lookback=2)
    events = detect_structure_events(candles, swing_result, source_data_id=source_data_id,
                                     as_of=as_of, config=config)
    overlays = automatic_drawings(candles, source_data_id=source_data_id, as_of=as_of,
                                  swing_result=swing_result, config=config)
    return Phase2Result(events, overlays, swing_result.data_quality, swing_result.quality_notes)
