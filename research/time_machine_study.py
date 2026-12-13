"""Does the time machine know anything? Out-of-sample check on sessions after its pools.

Part A (grid, fixed before results): on every full session from --start, at each bar close
09:30, 09:45 .. 14:30, both directions, stop 1 ATR and target 1.5 ATR from the close (the
thesis desk's minimum reward/risk). Each estimate's p(target first) is compared with what the
session actually did (Brier score against a constant probability), and realised net points are
grouped by verdict. The pool for a day only holds earlier days.

Part B: the engine's real paper trades from --start (data/<day>/paper_trades.csv, the closed
row of each position): the time machine at the trade's decision bar with the engine's own
entry spot, spot stop and first target, against the trade's actual result.

    python -m research.time_machine_study --start 2026-10-08 --live-data <app>/data
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from research import time_machine as tm

GRID_CLOSES = [f"{h:02d}:{m:02d}" for h in range(9, 15) for m in (0, 15, 30, 45)
               if "09:30" <= f"{h:02d}:{m:02d}" <= "14:30"]
STOP_ATR, TARGET_ATR = 1.0, 1.5


def decision_slot(close_clock):
    start = (datetime.strptime(close_clock, "%H:%M") - timedelta(minutes=5)).strftime("%H:%M")
    return tm.SLOT.get(start)


def grid_cases(machine, start):
    for day in machine.days:
        if day < start:
            continue
        for clock in GRID_CLOSES:
            slot = decision_slot(clock)
            entry, atr = machine.sessions[day][slot, 3], machine.atrs[day][slot]
            for direction in (1, -1):
                yield clock, tm.Plan(day, slot, direction, entry, entry - direction * STOP_ATR * atr,
                                     entry + direction * TARGET_ATR * atr, atr)


def engine_trades(live_data, start):
    trades = {}
    for folder in sorted(Path(live_data).glob("20??-??-??")):
        if folder.name < start or not (folder / "paper_trades.csv").exists():
            continue
        with open(folder / "paper_trades.csv", newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row.get("status") == "CLOSED":
                    trades[row["position_id"]] = row          # last CLOSED row wins
    return list(trades.values())


def brier(p, y):
    p, y = np.asarray(p, float), np.asarray(y, float)
    return float(np.mean((p - y) ** 2))


def part_a(machine, start, replays, seed):
    rows = []
    for clock, plan in grid_cases(machine, start):
        outcome, net = machine.realised(plan)
        estimates = machine.run(plan, replays, seed)
        if any(v is None for v in estimates.values()):
            continue
        rows.append({"day": plan.day, "close": clock, "direction": plan.direction, "outcome": outcome,
                     "net": net, "estimates": estimates})
    report = {"cases": len(rows), "sessions": len({r["day"] for r in rows}),
              "realised_target_first": round(float(np.mean([r["outcome"] == tm.TARGET for r in rows])), 3)
              if rows else None,
              "realised_mean_net_points": round(float(np.mean([r["net"] for r in rows])), 2) if rows else None,
              "variants": {}}
    for name in tm.VARIANTS:
        p = [r["estimates"][name]["p_target"] for r in rows]
        y = [r["outcome"] == tm.TARGET for r in rows]
        constant = float(np.mean(p))
        b, b0 = brier(p, y), brier([constant] * len(p), y)
        by_verdict = defaultdict(list)
        for r in rows:
            by_verdict[r["estimates"][name]["verdict"]].append(r["net"])
        expected = np.array([r["estimates"][name]["expected_net_points"] for r in rows])
        realised = np.array([r["net"] for r in rows])
        rank = lambda a: np.argsort(np.argsort(a))
        spearman = float(np.corrcoef(rank(expected), rank(realised))[0, 1]) if len(rows) > 2 else None
        # Direction choice: at each (day, close) pick the side with the higher expectation.
        pairs = defaultdict(dict)
        for r in rows:
            pairs[(r["day"], r["close"])][r["direction"]] = r
        edge = [(a if a["estimates"][name]["expected_net_points"] >= b_["estimates"][name]["expected_net_points"]
                 else b_)["net"] - (b_ if a["estimates"][name]["expected_net_points"] >= b_["estimates"][name]["expected_net_points"]
                                    else a)["net"]
                for a, b_ in (tuple(v.values()) for v in pairs.values() if len(v) == 2)]
        report["variants"][name] = {
            "mean_predicted_target_first": round(constant, 3),
            "brier": round(b, 4), "brier_constant": round(b0, 4),
            "brier_skill": round(1 - b / b0, 4) if b0 else None,
            "spearman_expected_vs_realised": round(spearman, 3) if spearman is not None else None,
            "by_verdict": {k: {"n": len(v), "mean_net_points": round(float(np.mean(v)), 2),
                               "share_positive": round(float(np.mean(np.array(v) > 0)), 3)}
                           for k, v in sorted(by_verdict.items())},
            "chosen_side_minus_other_mean_points": round(float(np.mean(edge)), 2) if edge else None,
            "chosen_side_better_share": round(float(np.mean(np.array(edge) > 0)), 3) if edge else None,
        }
    return report, rows


def part_b(machine, live_data, start, replays, seed):
    out = []
    for row in engine_trades(live_data, start):
        opened = datetime.fromisoformat(row["opened_at"])
        day = opened.date().isoformat()
        floor = opened.replace(minute=opened.minute - opened.minute % 5, second=0, microsecond=0)
        slot = decision_slot(floor.strftime("%H:%M"))
        item = {"position_id": row["position_id"], "day": day, "direction": row["direction"],
                "exit_reason": row.get("exit_reason"), "engine_net_rupees": float(row["total_pnl"] or 0)}
        if day not in machine.sessions or slot is None:
            item["skipped"] = "session not complete in the data" if day not in machine.sessions else "outside grid"
            out.append(item)
            continue
        direction = 1 if row["direction"] == "CALL" else -1
        plan = tm.Plan(day, slot, direction, float(row["entry_spot"]), float(row["stop"]),
                       float(row["target1"]), float(machine.atrs[day][slot]))
        estimates = machine.run(plan, replays, seed)
        item.update({"decision_close": floor.strftime("%H:%M"), "entry_spot": plan.entry, "stop": plan.stop,
                     "target1": plan.target, "risk_points": round(plan.risk, 1),
                     "reward_points": round(abs(plan.target - plan.entry), 1),
                     "index_path_outcome": {1: "TARGET", -1: "STOP", 0: "NEITHER"}[machine.realised(plan)[0]],
                     "estimates": estimates})
        out.append(item)
    scored = [t for t in out if "estimates" in t and all(t["estimates"].values())]
    summary = {}
    for name in tm.VARIANTS:
        groups = defaultdict(list)
        for t in scored:
            groups[t["estimates"][name]["verdict"]].append(t["engine_net_rupees"])
        summary[name] = {k: {"trades": len(v), "net_rupees": round(sum(v), 2),
                             "winners": sum(x > 0 for x in v)} for k, v in sorted(groups.items())}
    return {"trades": len(out), "scored": len(scored),
            "total_net_rupees": round(sum(t["engine_net_rupees"] for t in scored), 2),
            "by_verdict": summary}, out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="2026-10-08")
    parser.add_argument("--live-data", type=Path, required=True)
    parser.add_argument("--since-live", default="2026-10-08")
    parser.add_argument("--replays", type=int, default=4000)
    parser.add_argument("--seed", type=int, default=19)
    parser.add_argument("--skip-engine", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("research/reports/time_machine"))
    args = parser.parse_args(argv)
    sessions = tm.load_sessions(live_data=args.live_data, since_live=args.since_live)
    machine = tm.TimeMachine(sessions)
    a, grid = part_a(machine, args.start, args.replays, args.seed)
    result = {"start": args.start, "seed": args.seed, "replays": args.replays,
              "sessions_loaded": len(sessions), "grid": a}
    trades = []
    if not args.skip_engine:
        result["engine"], trades = part_b(machine, args.live_data, args.start, args.replays, args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"study_{args.start}"
    (args.out / f"{stem}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    (args.out / f"{stem}_trades.json").write_text(json.dumps(trades, indent=1, default=str), encoding="utf-8")
    (args.out / f"{stem}_grid.json").write_text(json.dumps(grid, default=str), encoding="utf-8")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
