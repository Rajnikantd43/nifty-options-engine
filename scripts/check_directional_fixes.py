"""What would DIRECTIONAL_FIXES have changed? Offline comparison over recorded sessions.

    python -m scripts.check_directional_fixes                 # every recorded day
    python -m scripts.check_directional_fixes --date 2026-12-11

Every recorded cycle is scored twice from the same saved inputs, with the original evidence rules
and with the corrected ones (docs/DIRECTIONAL_FIXES.md). It counts how often the scores and the
candidate differ and lists the cycles where the candidate does. It is NOT a profitability test: no
fills, costs or P&L. Nothing is sent, and no journal or setting is changed.
"""

import argparse
import json
import logging
import sys
from collections import Counter
from dataclasses import replace
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.alerts.manager import AlertManager  # noqa: E402
from app.analysis import signal_engine  # noqa: E402
from app.config.settings import load_settings  # noqa: E402
from app.engine.analysis_engine import AnalysisEngine  # noqa: E402
from app.replay.recorded_inputs import decode  # noqa: E402
from app.replay.replay_engine import available_days, load_candles  # noqa: E402
from app.risk.risk_engine import DayState, RiskEngine  # noqa: E402
from app.storage.csv_store import CsvStore  # noqa: E402


def signal(inputs, settings, fixed: bool):
    settings = replace(settings, strategy=replace(settings.strategy, directional_fixes=fixed))
    engine = AnalysisEngine(settings, RiskEngine(settings, DayState(day=inputs.now.date())),
                            AlertManager(settings, []))
    s = engine.build_snapshot(inputs)
    return signal_engine.evaluate(
        timestamp=s.timestamp, spot=s.spot, technical=s.technical, structure=s.structure, levels=s.levels,
        volatility=s.volatility, option_metrics=s.option_metrics, regime=s.regime, health=s.health,
        settings=settings)


def compare_day(settings, day: date) -> dict:
    store = CsvStore(settings, day)
    rows = store.read("decision_inputs.csv")        # read first: a running session may append candles
    candles = load_candles(store, settings.strategy.analysis_interval_minutes)
    out = {"day": day.isoformat(), "cycles": 0, "score_changed": 0, "unreadable": 0, "changed": []}
    seen = set()
    for row in rows:
        if row.get("timestamp") in seen:
            continue
        seen.add(row.get("timestamp"))
        try:
            inputs, saved, *_ = decode(row["input_json"], settings, candles)
            old, new = signal(inputs, saved, False), signal(inputs, saved, True)
        except (ValueError, KeyError, TypeError):
            out["unreadable"] += 1
            continue
        out["cycles"] += 1
        before = (old.bullish_score, old.bearish_score)
        after = (new.bullish_score, new.bearish_score)
        out["score_changed"] += before != after
        if old.candidate is not new.candidate:
            out["changed"].append({"at": inputs.now.isoformat(), "from": str(old.candidate), "to": str(new.candidate),
                                   "score_from": before, "score_to": after})
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args(argv)
    settings = load_settings()
    days = [compare_day(settings, day) for day in ([args.date] if args.date else available_days(settings))]
    days = [d for d in days if d["cycles"] or d["unreadable"]]
    if args.json:
        print(json.dumps(days, indent=1))
        return 0 if days else 1
    if not days:
        print("No recorded decision inputs found.")
        return 1
    cycles, moves = sum(d["cycles"] for d in days), Counter()
    for d in days:
        for c in d["changed"]:
            moves[f"{c['from']} -> {c['to']}"] += 1
            print(f"{c['at'][:16]}  {c['from']} {c['score_from']}  ->  {c['to']} {c['score_to']}")
    print(f"\n{len(days)} day(s), {cycles} cycles: scores differ in {sum(d['score_changed'] for d in days)}, "
          f"candidate differs in {sum(moves.values())}, unreadable {sum(d['unreadable'] for d in days)}")
    for move, count in moves.most_common():
        print(f"  {move}: {count}")
    print("Signals only: not a profitability test.")
    return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
