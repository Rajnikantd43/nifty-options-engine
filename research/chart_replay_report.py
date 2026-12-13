"""Generate a read-only parity report from selected pre-holdout market snapshots.

Example:
  python -m research.chart_replay_report --day 2026-10-08 --snapshots 2026-10-08T12:35:02+05:30,2026-10-08T12:40:02+05:30
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from research.chart_replay import REPLAY_VERSION, replay_recorded_day

ROOT = Path(__file__).resolve().parents[1]


def run(day: str, snapshots: list[str], output: Path | None = None) -> Path:
    observations = replay_recorded_day(day, data_root=ROOT / "data",
                                      snapshot_timestamps=snapshots)
    report = {
        "replay_version": REPLAY_VERSION,
        "day": day,
        "holdout_accessed": False,
        "receipt_time_claim": False,
        "limitations": ["feature-time reconstruction from candle timestamps",
                        "not proof of live feed receipt availability",
                        "no outcomes or profitability calculated"],
        "observations": [{
            "as_of": observation.as_of.isoformat(),
            "source_data_id": observation.source_data_id,
            "candle_count": observation.candle_count,
            "snapshot_id": observation.snapshot.snapshot_id,
            "feature_fingerprint": observation.snapshot.feature_fingerprint,
            "regime_context": observation.snapshot.regime_context,
            "event_count": len(observation.snapshot.events),
            "event_id_count": len(observation.snapshot.events),
            "event_id_digest": hashlib.sha256(
                "\n".join(event.event_id for event in observation.snapshot.events).encode("ascii")
            ).hexdigest(),
            "new_event_count": len(observation.newly_available_event_ids),
            "new_event_ids_sample": observation.newly_available_event_ids[:20],
            "replayed_snapshot_id": observation.repeated_snapshot_id,
            "replay_parity": observation.replay_parity,
            "source_rows_reordered": observation.source_rows_reordered,
            "quality_flags": observation.snapshot.quality_flags,
        } for observation in observations],
    }
    destination = output or ROOT / "research" / "reports" / "chart_replay" / (
        f"preholdout-{day}-{datetime.now().strftime('%Y%m%dT%H%M%S')}.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, sort_keys=True, indent=2)
        stream.write("\n")
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True)
    parser.add_argument("--snapshots", required=True,
                        help="comma-separated exact timestamps from market_snapshots.csv")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    path = run(args.day, [item.strip() for item in args.snapshots.split(",") if item.strip()], args.out)
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
