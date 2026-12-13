"""Create a static shadow-monitor example from a bounded pre-holdout snapshot."""

from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from app.utils.time_utils import parse_iso
from research.chart_replay import (
    _read_candles,
    _read_snapshot_rows,
    _source_id,
    DEFAULT_PROTECTED_FROM,
)
from research.chart_monitor_report import build_observation_report, render_observation_report
from research.chart_phase2 import analyze_chart
from research.chart_phase2_render import render_detected_chart
from research.chart_research_adapter import adapt_phase2_result

ROOT = Path(__file__).resolve().parents[1]


def generate(day: str, snapshot_timestamp: str, output_dir: Path | None = None) -> tuple[Path, Path]:
    target_day = date.fromisoformat(day)
    if target_day >= DEFAULT_PROTECTED_FROM:
        raise ValueError("sample generator is restricted to pre-holdout recorded sessions")
    folder = ROOT / "data" / day
    rows = _read_snapshot_rows(folder / "market_snapshots.csv")
    match = next((row for row in rows if row["timestamp"] == snapshot_timestamp), None)
    if match is None:
        raise ValueError("requested timestamp is not an exact recorded snapshot")
    as_of = parse_iso(snapshot_timestamp)
    candle_start = parse_iso(match["candle_start"])
    if candle_start + timedelta(minutes=5) > as_of:
        raise ValueError("snapshot references a candle not yet closed")
    candles, reordered = _read_candles(folder / "candles_5m.csv", as_of, max_bars=400)
    source_id = _source_id(candles, match)
    phase = analyze_chart(candles, source_data_id=source_id, as_of=as_of)
    snapshot = adapt_phase2_result(phase, source_data_id=source_id, as_of=as_of,
                                   instrument=candles[-1].instrument_key,
                                   timeframe=f"{candles[-1].interval_minutes}m",
                                   regime_context=match.get("regime") or None)
    if reordered:
        from dataclasses import replace
        snapshot = replace(snapshot, quality_flags=tuple(sorted(
            {*snapshot.quality_flags, "SOURCE_ROWS_REORDERED_BY_TIMESTAMP"})))
    report = build_observation_report(snapshot, candles, as_of=as_of)
    destination = output_dir or ROOT / "research" / "reports" / "chart_shadow_monitor" / "examples"
    destination.mkdir(parents=True, exist_ok=True)
    stem = f"{day}-{as_of.strftime('%H%M%S')}"
    report_path = destination / f"{stem}.md"
    metadata_path = destination / f"{stem}.json"
    chart_path = destination / f"{stem}.png"
    text = render_observation_report(report)
    payload = json.dumps({"sample_only": True, "holdout_accessed": False,
                          "source_data_id": source_id, "snapshot_id": snapshot.snapshot_id,
                          "as_of": as_of.isoformat(), "source_rows_reordered": reordered,
                          "report_path": report_path.name, "chart_path": chart_path.name},
                         sort_keys=True, indent=2) + "\n"
    report_path.write_text(text + "\n", encoding="utf-8")
    metadata_path.write_text(payload, encoding="utf-8")
    render_detected_chart(candles, chart_path, source_data_id=source_id, as_of=as_of,
                          data_quality_flags=("SOURCE_ROWS_REORDERED_BY_TIMESTAMP",)
                          if reordered else ())
    return report_path, chart_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True)
    parser.add_argument("--snapshot", required=True)
    args = parser.parse_args(argv)
    report, chart = generate(args.day, args.snapshot)
    print(json.dumps({"report": str(report), "chart": str(chart)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
