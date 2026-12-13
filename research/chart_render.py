"""Deterministic, research-only rendering for closed candles and typed overlays."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from textwrap import fill
from typing import Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import StrMethodFormatter

from app.market_data.models import Candle
from app.utils.time_utils import require_aware
from research.chart_intelligence import DrawingOverlay


_LAYER_COLORS = {
    "swing": "#087f8c",
    "structure": "#b44b36",
    "liquidity": "#bb7a00",
    "support_resistance": "#6753a3",
    "indicator": "#4c7c39",
    "pattern": "#bc4f84",
    "trade_research": "#384b59",
    "quality": "#a22b2b",
}


def render_chart(
    candles: Sequence[Candle],
    overlays: Sequence[DrawingOverlay],
    output: str | Path,
    *,
    as_of: datetime,
    enabled_layers: frozenset[str] | None = None,
    source_data_id: str,
    feature_version: str,
    data_quality: str = "GOOD",
    data_quality_flags: Sequence[str] = (),
) -> Path:
    """Render supplied confirmed observations; never run or infer detectors here."""
    as_of = require_aware(as_of)
    if not source_data_id or not feature_version:
        raise ValueError("source_data_id and feature_version are required")
    closed = [c for c in candles if c.closed and
              require_aware(c.start) + timedelta(minutes=c.interval_minutes) <= as_of]
    closed.sort(key=lambda candle: candle.start)
    if not closed:
        raise ValueError("no closed candles are available as of the requested timestamp")
    instrument = closed[0].instrument_key
    interval = closed[0].interval_minutes
    if any(c.instrument_key != instrument or c.interval_minutes != interval for c in closed):
        raise ValueError("chart candles must use one instrument and timeframe")
    bars_by_start = {c.start: index for index, c in enumerate(closed)}
    selected = [overlay for overlay in overlays
                if overlay.instrument == instrument
                and overlay.timeframe == f"{interval}m"
                and overlay.source_data_id == source_data_id
                and overlay.available_at(as_of)
                and require_aware(overlay.confirmation_timestamp) <= as_of
                and all(anchor.timestamp in {c.start for c in closed} for anchor in overlay.anchors)
                and (enabled_layers is None or overlay.overlay_type in enabled_layers)]

    fig, ax = plt.subplots(figsize=(13, 6.5), dpi=120)
    for index, candle in enumerate(closed):
        color = "#237a57" if candle.close >= candle.open else "#bd4938"
        ax.plot((index, index), (candle.low, candle.high), color=color, linewidth=0.9, zorder=2)
        body_low, body_high = sorted((candle.open, candle.close))
        ax.add_patch(Rectangle((index - 0.32, body_low), 0.64,
                               max(body_high - body_low, 0.01), color=color, zorder=3))

    labeled = []
    seen_label_groups = set()
    for overlay in selected:
        if not overlay.label or not (overlay.anchors or overlay.price_levels):
            continue
        group = (overlay.overlay_type, overlay.detector_name)
        if group in seen_label_groups:
            continue
        seen_label_groups.add(group)
        labeled.append(overlay)
    labels_to_show = {id(overlay): index for index, overlay in enumerate(labeled[-3:])}
    for overlay in selected:
        color = _LAYER_COLORS.get(overlay.overlay_type, "#51565c")
        x_values = [bars_by_start.get(anchor.timestamp, 0) for anchor in overlay.anchors]
        prices = [anchor.price for anchor in overlay.anchors]
        if overlay.lower_price is not None and overlay.upper_price is not None:
            x_start = x_values[0] - 0.5 if x_values else -0.5
            ax.add_patch(Rectangle((x_start, overlay.lower_price), len(closed) - x_start - 0.5,
                                   overlay.upper_price - overlay.lower_price,
                                   color=color, alpha=0.13, zorder=1))
        if len(x_values) >= 2:
            if overlay.label == "confirmed parallel channel" and len(x_values) == 4:
                ax.plot(x_values[:2], prices[:2], color=color, linewidth=1.25, zorder=4)
                ax.plot(x_values[2:], prices[2:], color=color, linewidth=1.25, zorder=4)
            else:
                ax.plot(x_values, prices, color=color, linewidth=1.25, zorder=4)
        elif len(x_values) == 1:
            ax.scatter(x_values, prices, color=color, s=28, zorder=5)
        elif overlay.price_levels:
            level = overlay.price_levels[0]
            ax.axhline(level.price, color=color, linewidth=1.0, linestyle="--", zorder=1)
        label_price = prices[-1] if prices else overlay.price_levels[0].price if overlay.price_levels else None
        if overlay.label and label_price is not None and id(overlay) in labels_to_show:
            label_index = labels_to_show[id(overlay)]
            caption = ("Fibonacci retracements" if overlay.detector_name == "fibonacci_retracement"
                     else overlay.label.replace("_", " ").title())
            caption = fill(caption, width=22)
            y_slot = 0.93 - label_index * 0.105
            ax.annotate(caption, (len(closed) - 0.5, label_price),
                    xytext=(1.025, y_slot), textcoords="axes fraction",
                        ha="left", va="center", fontsize=7, color=color,
                    annotation_clip=False,
                        bbox={"boxstyle": "round,pad=0.15", "facecolor": "white",
                              "edgecolor": color, "alpha": 0.85})

    lows = [c.low for c in closed]
    highs = [c.high for c in closed]
    span = max(highs) - min(lows)
    pad = max(span * 0.06, 1.0)
    ax.set_xlim(-1, len(closed) + 7)
    ax.set_ylim(min(lows) - pad, max(highs) + pad)
    tick_step = max(1, len(closed) // 12)
    ticks = list(range(0, len(closed), tick_step))
    ax.set_xticks(ticks, [closed[index].start.strftime("%H:%M") for index in ticks])
    ax.set_ylabel("Price")
    ax.yaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
    ax.grid(alpha=0.18)
    display_instrument = "NIFTY 50" if instrument == "NSE_INDEX|Nifty 50" else instrument
    ax.set_title(f"{display_instrument} {interval}m | as of {as_of.isoformat()} | {feature_version}", loc="left")
    quality = ",".join(sorted(set(data_quality_flags))) or data_quality
    source_short = source_data_id[:12]
    fig.text(0.01, 0.01,
             f"Source: {source_short} | quality: {quality} | overlays: {len(selected)} | research only",
             fontsize=7, color="#555555")
    fig.subplots_adjust(left=0.09, right=0.78, bottom=0.11, top=0.90)
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(target, format="png", metadata={"Software": "research.chart_render"})
    plt.close(fig)
    return target
