"""Compare recorded observations offline, without altering the live session."""
import argparse
from collections import Counter
from datetime import date
import json
import logging
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config.settings import load_settings
from app.market_data.models import Candidate
from app.replay.flexibility import evaluate
from app.replay.recorded_inputs import decode
from app.replay.replay_engine import load_candles
from app.storage.csv_store import CsvStore
from app.utils.runtime_status import write_status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    settings = load_settings()
    store = CsvStore(settings, args.date)
    # Read journal rows first: later appended candles cannot add new observations.
    recorded = store.read("decision_inputs.csv")
    candles = load_candles(store, 5)
    results = {"recorded_rules": [], "rr_1_3": [], "rr_1_3_breakout_room_0_5": []}
    seen = set()
    skipped_capital = 0
    errors = 0
    for row in recorded:
        if row.get("timestamp") in seen:
            continue
        seen.add(row.get("timestamp"))
        try:
            inputs, saved, lot, ai, enabled = decode(row["input_json"], settings, candles)
            if saved.risk.paper_capital != settings.risk.paper_capital:
                skipped_capital += 1
                continue
            base = evaluate(inputs, saved, lot, ai, enabled)
            candidate = Candidate(base["candidate"])
            results["recorded_rules"].append(base)
            results["rr_1_3"].append(evaluate(inputs, saved, lot, ai, enabled, rr=1.3,
                                              original_candidate=candidate))
            results["rr_1_3_breakout_room_0_5"].append(evaluate(inputs, saved, lot, ai, enabled,
                rr=1.3, breakout_room=0.5, original_candidate=candidate))
        except (ValueError, KeyError, TypeError):
            errors += 1
            break
    report = {"date": args.date.isoformat(), "mode": "OFFLINE_INDEPENDENT_OBSERVATION_COMPARISON",
        "limitations": ["Not a portfolio replay or profitability test; no hypothetical P&L calculated.",
            "Day state resets per observation: daily losses, existing positions and cooldowns are not reconstructed.",
            "Saved AI review reused only when candidate is unchanged; new candidates require a new review.",
            "No fills or costs inferred; affordability uses the existing stop model, not a guaranteed loss cap.",
            "Current day may be incomplete. Live settings, process, alerts and journal are not modified."],
        "skipped_other_capital": skipped_capital, "decode_errors": errors,
        "summary": {name: dict(Counter(row["decision"] for row in rows)) for name, rows in results.items()},
        "observations": results}
    path = settings.storage.research_path() / f"flexibility-{args.date}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_status(path, report)
    print(json.dumps({key: value for key, value in report.items() if key != "observations"}, indent=2))
    print(f"Report: {path}")
    return 1 if errors or not results["recorded_rules"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
