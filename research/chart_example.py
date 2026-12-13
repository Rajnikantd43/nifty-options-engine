"""Generate a research-only chart with confirmed swing overlays from historical IS data.

    python -m research.chart_example 2024-10-01
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_intelligence import AnchorPoint, DrawingOverlay, build_confirmed_swings
from research.chart_render import render_chart
from research.data_profile import profile_index

ROOT = Path(__file__).resolve().parents[1]


def generate(day: str, output: Path | None = None) -> Path:
    rows, profile = profile_index("NIFTY", day, day)
    if profile["status"] == "BLOCKED" or day not in rows:
        raise ValueError(f"historical NIFTY source is unavailable or blocked: {profile['status']}")
    source_id = profile["bounded_rows_sha256"]
    candles = [Candle("NSE_INDEX|Nifty 50", datetime.fromisoformat(row[0]).astimezone(IST),
                      5, *row[1:], closed=True) for row in rows[day]]
    as_of = candles[-1].start + timedelta(minutes=candles[-1].interval_minutes)
    result = build_confirmed_swings(candles, source_data_id=source_id, as_of=as_of)
    overlays = tuple(DrawingOverlay(
        instrument=event.instrument,
        timeframe=event.timeframe,
        source_data_id=event.source_data_id,
        observation_timestamp=event.observation_timestamp,
        confirmation_timestamp=event.confirmation_timestamp,
        earliest_available_timestamp=event.earliest_available_timestamp,
        detector_name=event.detector_name,
        detector_version=event.detector_version,
        configuration_fingerprint=event.configuration_fingerprint,
        parameters=event.parameters,
        price_levels=event.price_levels,
        direction=event.direction,
        invalidation_rules=event.invalidation_rules,
        data_quality=event.data_quality,
        overlay_type="swing",
        anchors=(AnchorPoint(event.pivot_timestamp, event.price_levels[0].price, event.event_type),),
        label=event.event_type,
    ) for event in result.events if event.pivot_timestamp is not None)
    target = output or ROOT / "research" / "reports" / "chart_intelligence" / f"nifty_{day}_swings.png"
    return render_chart(candles, overlays, target, as_of=as_of, source_data_id=source_id,
                        feature_version="confirmed-swing-adapter/1.0.0",
                        data_quality=f"{profile['status']}/{result.data_quality.value}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", help="historical date, preferably in exposed IS data")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    path = generate(args.day, args.out)
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
