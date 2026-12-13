"""Automatic research chart rendering from Phase 2 deterministic detections."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Sequence

from app.market_data.models import Candle
from research.chart_phase2 import DetectorConfig, analyze_chart
from research.chart_render import render_chart


ALL_LAYERS = frozenset({"swing", "structure", "liquidity", "support_resistance",
                        "indicator", "pattern", "trade_research", "quality"})
LAYER_LIMITS = {"structure": 4, "liquidity": 2, "support_resistance": 3,
                "pattern": 2, "indicator": 3, "trade_research": 3, "quality": 2}
MAX_OVERLAYS = 12


def select_chart_overlays(overlays, enabled_layers: frozenset[str] | None = None):
    """Deduplicate stable drawings and cap repeated labels per layer/category."""
    candidates = [overlay for overlay in overlays
                  if enabled_layers is None or overlay.overlay_type in enabled_layers]
    candidates.sort(key=lambda item: (item.confirmation_timestamp, item.observation_timestamp),
                    reverse=True)
    selected = []
    seen_keys = set()
    group_counts: dict[tuple[str, str, str], int] = {}
    layer_counts: dict[str, int] = {}
    for overlay in candidates:
        key = (overlay.overlay_type, overlay.detector_name, overlay.label,
               tuple((level.name, level.price) for level in overlay.price_levels),
               overlay.lower_price, overlay.upper_price,
               tuple((anchor.timestamp, anchor.price, anchor.role) for anchor in overlay.anchors))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        group = (overlay.overlay_type, overlay.detector_name, overlay.label)
        group_limit = 1 if overlay.overlay_type in {"structure", "pattern", "support_resistance"} else 2
        if group_counts.get(group, 0) >= group_limit:
            continue
        if layer_counts.get(overlay.overlay_type, 0) >= LAYER_LIMITS.get(overlay.overlay_type, 6):
            continue
        selected.append(overlay)
        group_counts[group] = group_counts.get(group, 0) + 1
        layer_counts[overlay.overlay_type] = layer_counts.get(overlay.overlay_type, 0) + 1
        if len(selected) >= MAX_OVERLAYS:
            break
    return tuple(reversed(selected))


def render_detected_chart(
    candles: Sequence[Candle],
    output: str | Path,
    *,
    source_data_id: str,
    as_of: datetime,
    enabled_layers: frozenset[str] | None = None,
    config: DetectorConfig = DetectorConfig(),
    data_quality_flags: Sequence[str] = (),
) -> Path:
    """Run only deterministic chart detectors and render their saved overlays."""
    analysis = analyze_chart(candles, source_data_id=source_data_id, as_of=as_of, config=config)
    layers = enabled_layers
    if layers is None:
        layers = ALL_LAYERS
    overlays = select_chart_overlays(analysis.overlays, layers)
    return render_chart(candles, overlays, output, as_of=as_of,
                        enabled_layers=layers, source_data_id=source_data_id,
                        feature_version="structure-patterns/1.0.0",
                        data_quality=analysis.swing_quality.value,
                        data_quality_flags=(*analysis.quality_notes, *data_quality_flags))
