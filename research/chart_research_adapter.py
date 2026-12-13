"""Typed, read-only projection of Phase 2 chart observations for research consumers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from research.chart_intelligence import AnchorPoint, ChartPatternEvent, DataQuality, FeatureRecord
from research.chart_phase2 import Phase2Result


ADAPTER_VERSION = "chart-research-adapter/1.0.0"


@dataclass(frozen=True)
class ResearchAnchor:
    role: str
    timestamp: datetime
    price: float


@dataclass(frozen=True)
class ResearchChartEvent:
    snapshot_id: str
    event_id: str
    feature_version: str
    instrument: str
    timeframe: str
    origin_timestamp: datetime
    confirmation_timestamp: datetime
    availability_timestamp: datetime
    category: str
    event_type: str
    direction: int | None
    regime_context: str | None
    anchors: tuple[ResearchAnchor, ...]
    invalidation_rule: tuple[str, ...]
    quality_flags: tuple[str, ...]
    evidence_provenance: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ResearchChartSnapshot:
    snapshot_id: str
    source_data_id: str
    instrument: str
    timeframe: str
    as_of: datetime
    feature_fingerprint: str
    adapter_version: str
    events: tuple[ResearchChartEvent, ...]
    quality_flags: tuple[str, ...]
    regime_context: str | None = None


def _canonical_digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _event_label(record: FeatureRecord) -> str:
    if isinstance(record, ChartPatternEvent):
        return record.pattern
    return str(getattr(record, "event_type", record.detector_name))


def _category(record: FeatureRecord, label: str, record_kind: str) -> str:
    if record_kind == "OVERLAY":
        if record.detector_name in {"liquidity_sweep", "fvg_ohlc_proxy",
                                    "supply_demand_ohlc_hypothesis", "fibonacci_retracement"}:
            return "LIQUIDITY_PATTERN_HYPOTHESIS"
        if record.detector_name == "confirmed_support_resistance":
            return "SUPPORT_RESISTANCE"
        return "DRAWING"
    if isinstance(record, ChartPatternEvent):
        return "GEOMETRIC_PATTERN"
    if label in {"SWING_HIGH", "SWING_LOW", "HIGHER_HIGH", "HIGHER_LOW", "LOWER_HIGH", "LOWER_LOW"}:
        return "MARKET_STRUCTURE"
    if "BREAK" in label or "RETEST" in label or "REJECTION" in label:
        return "BREAKOUT_RETEST"
    if "EQUAL_" in label:
        return "LIQUIDITY_PATTERN_HYPOTHESIS"
    if label.startswith("RANGE_"):
        return "RANGE_STATE"
    return "MARKET_STRUCTURE"


def _record_projection(record: FeatureRecord, record_kind: str) -> dict:
    label = _event_label(record)
    origin = getattr(record, "pivot_timestamp", None) or record.observation_timestamp
    anchors = getattr(record, "anchors", ())
    projected_anchors = [
        (anchor.role, anchor.timestamp.isoformat(), anchor.price)
        for anchor in anchors
    ]
    projected_anchors.extend((level.name, origin.isoformat(), level.price)
                             for level in record.price_levels)
    event_identity = {
        "kind": record_kind,
        "instrument": record.instrument,
        "timeframe": record.timeframe,
        "event_type": label,
        "detector": record.detector_name,
        "version": record.detector_version,
        "direction": record.direction,
        "origin": origin.isoformat(),
        "confirmation": record.confirmation_timestamp.isoformat(),
        "config": record.configuration_fingerprint,
        "anchors": projected_anchors,
    }
    event_id = _canonical_digest(event_identity)
    quality = []
    if record.data_quality is not DataQuality.GOOD:
        quality.append(f"DATA_{record.data_quality.value}")
    for timeframe, status in record.higher_timeframe_availability:
        if status != "COMPLETE":
            quality.append(f"MTF_{timeframe}_{status}")
    if record.detector_name in {"liquidity_sweep", "fvg_ohlc_proxy", "supply_demand_ohlc_hypothesis"}:
        quality.append("OHLC_PATTERN_HYPOTHESIS_NOT_OBSERVED_ORDER_FLOW")
    return {
        "event_id": event_id,
        "event_identity": event_identity,
        "projection": {
            "feature_version": record.detector_version,
            "instrument": record.instrument,
            "timeframe": record.timeframe,
            "origin_timestamp": origin.isoformat(),
            "confirmation_timestamp": record.confirmation_timestamp.isoformat(),
            "availability_timestamp": record.earliest_available_timestamp.isoformat(),
            "category": _category(record, label, record_kind),
            "event_type": label,
            "direction": record.direction,
            "anchors": projected_anchors,
            "invalidation_rule": record.invalidation_rules,
            "quality_flags": tuple(sorted(set(quality))),
            "evidence_provenance": tuple(sorted({
                ("source_data_id", record.source_data_id),
                ("detector", record.detector_name),
                ("detector_version", record.detector_version),
                ("configuration_fingerprint", record.configuration_fingerprint),
                ("record_kind", record_kind),
            })),
        },
    }


def adapt_phase2_result(result: Phase2Result, *, source_data_id: str, as_of: datetime,
                        instrument: str, timeframe: str,
                        regime_context: str | None = None) -> ResearchChartSnapshot:
    """Project confirmed events/drawings to immutable IDs without decisions or orders."""
    records: list[tuple[FeatureRecord, str]] = []
    for event in result.events:
        if event.available_at(as_of):
            records.append((event, "EVENT"))
    for overlay in result.overlays:
        if overlay.available_at(as_of):
            records.append((overlay, "OVERLAY"))

    projected = [_record_projection(record, kind) for record, kind in records]
    projected.sort(key=lambda item: (item["projection"]["availability_timestamp"],
                                     item["event_id"]))
    feature_payload = [{"identity": item["event_identity"],
                        "projection": item["projection"]} for item in projected]
    feature_fingerprint = _canonical_digest(feature_payload)
    quality_flags = set()
    if result.swing_quality is not DataQuality.GOOD:
        quality_flags.add(f"INPUT_{result.swing_quality.value}")
    for note in result.quality_notes:
        quality_flags.add("NOTE_" + note.upper().replace(" ", "_"))
    snapshot_id = _canonical_digest({
        "adapter_version": ADAPTER_VERSION,
        "source_data_id": source_data_id,
        "instrument": instrument,
        "timeframe": timeframe,
        "as_of": as_of.isoformat(),
        "feature_fingerprint": feature_fingerprint,
        "regime_context": regime_context,
    })
    events = tuple(ResearchChartEvent(
        snapshot_id=snapshot_id,
        event_id=item["event_id"],
        feature_version=item["projection"]["feature_version"],
        instrument=item["projection"]["instrument"],
        timeframe=item["projection"]["timeframe"],
        origin_timestamp=datetime.fromisoformat(item["projection"]["origin_timestamp"]),
        confirmation_timestamp=datetime.fromisoformat(item["projection"]["confirmation_timestamp"]),
        availability_timestamp=datetime.fromisoformat(item["projection"]["availability_timestamp"]),
        category=item["projection"]["category"],
        event_type=item["projection"]["event_type"],
        direction=item["projection"]["direction"],
        regime_context=regime_context,
        anchors=tuple(ResearchAnchor(role, datetime.fromisoformat(timestamp), price)
                      for role, timestamp, price in item["projection"]["anchors"]),
        invalidation_rule=item["projection"]["invalidation_rule"],
        quality_flags=item["projection"]["quality_flags"],
        evidence_provenance=item["projection"]["evidence_provenance"],
    ) for item in projected)
    return ResearchChartSnapshot(snapshot_id, source_data_id, instrument, timeframe,
                                 as_of, feature_fingerprint, ADAPTER_VERSION, events,
                                 tuple(sorted(quality_flags)), regime_context)
