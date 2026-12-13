"""Read-only market-observation report for independent research monitors."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from app.market_data.models import Candle
from app.utils.time_utils import require_aware
from research.chart_research_adapter import ResearchChartSnapshot
from research.chart_phase2 import timeframe_availability
from research.decision.mtf import closed_bars


@dataclass(frozen=True)
class ResearchCandidateAnnotation:
    label: str
    provenance_id: str


@dataclass(frozen=True)
class TimeframeDirection:
    timeframe: str
    status: str
    direction: str


@dataclass(frozen=True)
class MarketObservationReport:
    snapshot_id: str
    as_of: datetime
    market_regime: str
    current_structure: tuple[str, ...]
    important_levels: tuple[str, ...]
    recent_observations: tuple[str, ...]
    supporting_evidence: tuple[str, ...]
    conflicting_evidence: tuple[str, ...]
    unavailable_evidence: tuple[str, ...]
    timeframe_context: tuple[TimeframeDirection, ...]
    warnings: tuple[str, ...]
    research_candidates: tuple[str, ...]


def _direction(previous: float, current: float) -> str:
    return "UP" if current > previous else "DOWN" if current < previous else "FLAT"


def _mtf(candles: Sequence[Candle], as_of: datetime) -> tuple[TimeframeDirection, ...]:
    base = sorted((c for c in candles if c.closed and c.interval_minutes == 5 and
                   require_aware(c.start) + timedelta(minutes=5) <= as_of),
                  key=lambda c: c.start)
    five_status = "COMPLETE" if base else "UNAVAILABLE"
    if base and any(a.start + timedelta(minutes=5) != b.start
                    and a.start.date() == b.start.date() for a, b in zip(base, base[1:])):
        five_status = "INCOMPLETE"
    if len(base) >= 2:
        five_direction = _direction(base[-2].close, base[-1].close)
    else:
        five_direction = "UNKNOWN"
    output = [TimeframeDirection("5m", five_status, five_direction)]
    rows = [(c.start, c.open, c.high, c.low, c.close) for c in base]
    availability = timeframe_availability(base, as_of=as_of)
    for minutes in (15, 30, 60):
        status, _ = availability[minutes]
        bars, excluded = closed_bars(rows, as_of, minutes)
        if status == "COMPLETE" and len(bars) >= 2:
            direction = _direction(bars[-2].close, bars[-1].close)
        elif status == "COMPLETE":
            direction = "INSUFFICIENT_HISTORY"
        else:
            direction = "UNKNOWN"
        output.append(TimeframeDirection(f"{minutes}m", status, direction))
    return tuple(output)


def build_observation_report(
    snapshot: ResearchChartSnapshot,
    candles: Sequence[Candle],
    *,
    as_of: datetime,
    stale_after: timedelta = timedelta(minutes=10),
    recent_window: timedelta = timedelta(minutes=60),
    candidates: Sequence[ResearchCandidateAnnotation] = (),
) -> MarketObservationReport:
    """Summarize observations only; this API cannot represent trade instructions."""
    as_of = require_aware(as_of)
    if snapshot.as_of != as_of:
        raise ValueError("snapshot and report as_of must match exactly")
    available = [event for event in snapshot.events
                 if event.availability_timestamp <= as_of]
    closed = sorted((c for c in candles if c.closed and
                     require_aware(c.start) + timedelta(minutes=c.interval_minutes) <= as_of),
                    key=lambda candle: candle.start)
    last_close = closed[-1].close if closed else None
    structure_types = {"SWING_HIGH", "SWING_LOW", "HIGHER_HIGH", "HIGHER_LOW",
                       "LOWER_HIGH", "LOWER_LOW", "BOS", "CHOCH"}
    current_by_type = {}
    for event in available:
        if event.category == "MARKET_STRUCTURE" and event.event_type in structure_types:
            current_by_type[event.event_type] = event
    current = tuple(event.event_type for event in sorted(
        current_by_type.values(), key=lambda item: item.availability_timestamp))[-8:]
    level_rows = {}
    explicit_level_drawings = {"confirmed_support_resistance", "equal_swing_liquidity",
                               "opening_range_high", "opening_range_low",
                               "previous_day_high", "previous_day_low",
                               "fibonacci_retracement", "liquidity_sweep"}
    for event in available:
        if (event.category in {"SUPPORT_RESISTANCE", "LIQUIDITY_PATTERN_HYPOTHESIS"}
                or (event.category == "DRAWING" and
                    dict(event.evidence_provenance).get("detector") in explicit_level_drawings)):
            for anchor in event.anchors:
                text = f"{event.event_type}: {anchor.price:.2f} ({anchor.role})"
                level_rows[text] = abs(anchor.price - (last_close if last_close is not None else anchor.price))
    levels = tuple(sorted(level_rows, key=lambda text: level_rows[text])[:8])
    recent_events = [event for event in available
                     if timedelta(0) <= as_of - event.availability_timestamp <= recent_window
                     and event.category in {"BREAKOUT_RETEST", "LIQUIDITY_PATTERN_HYPOTHESIS"}]
    recent_by_key = {}
    for event in recent_events:
        key = (event.event_type, event.direction, event.availability_timestamp)
        recent_by_key[key] = event
    recent = tuple(
        f"{event.availability_timestamp:%H:%M} {event.event_type} "
        f"{event.direction if event.direction is not None else 'direction unknown'}"
        for event in sorted(recent_by_key.values(), key=lambda item: item.availability_timestamp)[-8:])

    directional_structure = [event for event in available
                             if event.category == "MARKET_STRUCTURE"
                             and event.direction in (-1, 1)]
    focal_direction = directional_structure[-1].direction if directional_structure else None
    evidence_events = [event for event in available
                       if timedelta(0) <= as_of - event.availability_timestamp <= recent_window
                       and event.direction in (-1, 1)
                       and event.category in {"MARKET_STRUCTURE", "BREAKOUT_RETEST",
                                              "GEOMETRIC_PATTERN"}]
    def unique_labels(items):
        return tuple(dict.fromkeys(event.event_type for event in items))
    if focal_direction is None:
        supporting = ()
        conflicting = ()
        unavailable = unique_labels(evidence_events)
    else:
        supporting = unique_labels([event for event in evidence_events
                                    if event.direction == focal_direction])
        conflicting = unique_labels([event for event in evidence_events
                                     if event.direction != focal_direction])
        unavailable = unique_labels([event for event in available
                                     if timedelta(0) <= as_of - event.availability_timestamp <= recent_window
                                     and event.direction is None and event.category in {
                                         "MARKET_STRUCTURE", "BREAKOUT_RETEST", "GEOMETRIC_PATTERN"}])

    warnings = list(snapshot.quality_flags)
    if not closed:
        warnings.append("NO_COMPLETED_CANDLES")
    else:
        latest_close = require_aware(closed[-1].start) + timedelta(minutes=closed[-1].interval_minutes)
        age = as_of - latest_close
        if age > stale_after:
            warnings.append(f"STALE_CANDLES_{int(age.total_seconds())}S")
        if any(a.start.date() == b.start.date() and
               b.start - a.start != timedelta(minutes=a.interval_minutes)
               for a, b in zip(closed, closed[1:])):
            warnings.append("INCOMPLETE_CANDLE_SEQUENCE")
    mtf = _mtf(candles, as_of)
    directions = {item.direction for item in mtf if item.status == "COMPLETE"
                  and item.direction in {"UP", "DOWN"}}
    if len(directions) > 1:
        warnings.append("MULTI_TIMEFRAME_DISAGREEMENT")
    elif len(directions) == 1:
        warnings.append("MULTI_TIMEFRAME_AGREEMENT_" + next(iter(directions)))
    return MarketObservationReport(
        snapshot_id=snapshot.snapshot_id, as_of=as_of,
        market_regime=snapshot.regime_context or "UNKNOWN",
        current_structure=current, important_levels=levels,
        recent_observations=recent,
        supporting_evidence=supporting, conflicting_evidence=conflicting,
        unavailable_evidence=unavailable, timeframe_context=mtf,
        warnings=tuple(sorted(set(warnings))),
        research_candidates=tuple(f"{candidate.label} [{candidate.provenance_id}]"
                                  for candidate in candidates),
    )


def render_observation_report(report: MarketObservationReport) -> str:
    """Create a concise report with no entry/stop/target fields or trade advice."""
    def lines(items: Sequence[str]) -> str:
        return "\n".join(f"- {item}" for item in items) if items else "- None recorded"

    mtf_lines = [f"{row.timeframe}: {row.status}; price direction {row.direction}"
                 for row in report.timeframe_context]
    return "\n".join((
        "# NIFTY Chart Market Observation",
        f"As of: {report.as_of.isoformat()}",
        f"Market regime: {report.market_regime}",
        f"Snapshot: {report.snapshot_id}",
        "Mode: research-only observations; no trade proposal",
        "",
        "## Confirmed Structure", lines(report.current_structure),
        "",
        "## Important Levels", lines(report.important_levels),
        "",
        "## Recent Breakout / Retest / Sweep Observations", lines(report.recent_observations),
        "",
        "## Supporting Evidence (relative to latest confirmed structure)", lines(report.supporting_evidence),
        "",
        "## Conflicting Evidence", lines(report.conflicting_evidence),
        "",
        "## Unavailable / Undirected Evidence", lines(report.unavailable_evidence),
        "",
        "## Multi-Timeframe Context", lines(mtf_lines),
        "",
        "## Data Quality", lines(report.warnings),
        "",
        "## Research Candidate Annotations", lines(report.research_candidates),
        "",
    ))
