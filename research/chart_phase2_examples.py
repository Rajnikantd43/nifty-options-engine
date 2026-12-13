"""Generate labeled Phase 2 chart examples from bounded historical IS sessions.

    python -m research.chart_phase2_examples
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_phase2 import analyze_chart
from research.data_profile import profile_index
from research.chart_phase2_render import render_detected_chart

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_START, EXAMPLE_END = "2024-01-03", "2024-12-31"


def generate(day: str, label: str, output_dir: Path | None = None) -> Path:
    rows, profile = profile_index("NIFTY", day, day)
    if profile["status"] == "BLOCKED" or day not in rows:
        raise ValueError(f"NIFTY source unavailable or blocked for {day}: {profile['status']}")
    source_id = profile["bounded_rows_sha256"]
    candles = [Candle("NSE_INDEX|Nifty 50", datetime.fromisoformat(row[0]).astimezone(IST),
                      5, *row[1:], closed=True) for row in rows[day]]
    as_of = candles[-1].start + timedelta(minutes=5)
    destination = output_dir or ROOT / "research" / "reports" / "chart_intelligence" / "phase2"
    path = destination / f"{day}_{label}.png"
    return render_detected_chart(candles, path, source_data_id=source_id, as_of=as_of)


def main() -> int:
    sessions, profile = profile_index("NIFTY", EXAMPLE_START, EXAMPLE_END)
    selected: dict[str, str] = {}
    for day, day_rows in sorted(sessions.items()):
        if profile["sessions"][day]["missing_slots"]:
            continue
        candles = [Candle("NSE_INDEX|Nifty 50", datetime.fromisoformat(row[0]).astimezone(IST),
                          5, *row[1:], closed=True) for row in day_rows]
        source_id = profile["bounded_rows_sha256"]
        as_of = candles[-1].start + timedelta(minutes=5)
        analysis = analyze_chart(candles, source_data_id=source_id, as_of=as_of)
        event_names = {getattr(event, "event_type", getattr(event, "pattern", ""))
                       for event in analysis.events}
        directions = {event.direction for event in analysis.events if event.direction in (-1, 1)}
        overlay_names = {overlay.detector_name for overlay in analysis.overlays}
        if "trend_structure" not in selected and event_names.intersection(
                {"HIGHER_HIGH", "HIGHER_LOW", "LOWER_HIGH", "LOWER_LOW", "BOS", "CHOCH"}):
            selected["trend_structure"] = day
        if "breakout" not in selected and any(name.startswith("RANGE_BREAKOUT_") for name in event_names):
            selected["breakout"] = day
        if "failed_breakout" not in selected and "FAILED_BREAKOUT" in event_names:
            selected["failed_breakout"] = day
        if "liquidity_sweep" not in selected and "liquidity_sweep" in overlay_names:
            selected["liquidity_sweep"] = day
        if "range_compression" not in selected and "RANGE_COMPRESSION" in event_names:
            selected["range_compression"] = day
        if ("ambiguous_no_signal" not in selected and not event_names.intersection(
            {"BOS", "CHOCH", "FAILED_BREAKOUT", "DOUBLE_TOP_CONFIRMED", "DOUBLE_BOTTOM_CONFIRMED",
             "TRIANGLE_BREAKOUT_UP", "TRIANGLE_BREAKOUT_DOWN", "BULL_FLAG_CONFIRMED",
             "BEAR_FLAG_CONFIRMED"}) and len(directions) != 1):
            selected["ambiguous_no_signal"] = day
        if len(selected) == 6:
            break
    required = {"trend_structure", "breakout", "failed_breakout", "liquidity_sweep",
                "range_compression", "ambiguous_no_signal"}
    missing = required - selected.keys()
    if missing:
        raise RuntimeError(f"No complete permitted session found for examples: {sorted(missing)}")
    for label, day in selected.items():
        print(generate(day, label))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
