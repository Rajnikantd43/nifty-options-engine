"""Replay a premium-based profit floor over recorded paper trades (12 Nov 2026, read-only).

Question: the 12 Nov live PUT was +630 at its best and closed -152 because the trailing stop
protects a NIFTY level while P&L is the option premium after costs. Would a floor on the
PREMIUM have done better, across every recorded trade?

Rules fixed BEFORE any result was looked at (no tuning on this sample):
  R1 break-even lock: once premium >= entry + 2 x round-trip cost per unit, exit if it falls
     back to entry + cost per unit.
  R2 half-profit lock: once premium >= entry + 2 x cost per unit, exit if it gives back half
     of the peak gain (floor never below entry + cost per unit).
A floor exit fills at the tick premium minus SLIP (conservative). Trades whose floor never
triggers keep their recorded result. Codex 12 Nov (look-ahead fix): the cost per unit that
arms and sets the floor is estimated at ENTRY only (buy + sell charges at the entry premium);
a simulated exit is charged at its own exit premium, never with the recorded exit's charges. Trades with partial exits keep their recorded result
(counted, not simulated). Inputs: data/<day>/paper_trades.csv and position_updates.csv
(one open position at a time, so the update window identifies the trade).
"""
import csv
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config.settings import Settings
from app.positions.charges import BUY, SELL, order_charges

SETTINGS = Settings()
SLIP = 0.5
ACTIVATE_COSTS = 2.0


def _rows(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def trades(day_dir):
    latest = {}
    for row in _rows(day_dir / "paper_trades.csv"):
        if row.get("position_id"):
            latest[row["position_id"]] = row
    return [r for r in latest.values() if r.get("status") == "CLOSED" and r.get("exit_premium")]


def ticks(day_dir, start, end):
    out = []
    for row in _rows(day_dir / "position_updates.csv"):
        try:
            moment = datetime.fromisoformat(row["timestamp"])
            premium = float(row["premium"])
        except (KeyError, ValueError, TypeError):
            continue
        if start <= moment <= end and premium > 0:
            out.append((moment, premium))
    return out


def simulate(entry, cost_unit, series, rule):
    """Return the floor-exit premium, or None when the floor never triggers."""
    armed, peak = False, entry
    for _, premium in series:
        peak = max(peak, premium)
        if not armed and premium >= entry + ACTIVATE_COSTS * cost_unit:
            armed = True
        if not armed:
            continue
        floor = entry + cost_unit
        if rule == "R2":
            floor = max(floor, entry + (peak - entry) / 2)
        if premium <= floor:
            return premium - SLIP
    return None


def run(data_dir):
    results = []
    for day_dir in sorted(Path(data_dir).iterdir()):
        if not (day_dir / "paper_trades.csv").exists() or not (day_dir / "position_updates.csv").exists():
            continue
        for row in trades(day_dir):
            entry = float(row["entry_premium"])
            qty = int(float(row["quantity"]))
            charges = float(row.get("charges") or 0.0)
            actual = float(row["total_pnl"])
            partial = abs(float(row.get("partial_pnl") or 0.0)) > 0
            start = datetime.fromisoformat(row["opened_at"])
            end = datetime.fromisoformat(row["closed_at"])
            series = ticks(day_dir, start, end)
            record = {"day": day_dir.name, "id": row["position_id"], "reason": row.get("exit_reason"),
                      "entry": entry, "qty": qty, "actual": actual, "ticks": len(series), "partial": partial,
                      "peak_gain": (max((p for _, p in series), default=entry) - entry) * qty - charges}
            buy = order_charges(entry, qty, BUY, SETTINGS) if qty else 0.0
            # Known at entry: buy charges plus sell charges at the entry premium.
            cost_unit = (buy + order_charges(entry, qty, SELL, SETTINGS)) / qty if qty else 0.0
            for rule in ("R1", "R2"):
                exit_at = None if partial or not series else simulate(entry, cost_unit, series, rule)
                if exit_at is None:
                    record[rule] = actual
                else:
                    record[rule] = (exit_at - entry) * qty - buy - order_charges(exit_at, qty, SELL, SETTINGS)
                record[rule + "_hit"] = exit_at is not None
            results.append(record)
    return results


def summary(results):
    def total(key):
        return sum(r[key] for r in results)
    n = len(results)
    out = {"trades": n, "sessions": len({r["day"] for r in results}),
           "no_ticks": sum(1 for r in results if not r["ticks"]),
           "partials_kept": sum(1 for r in results if r["partial"]), "actual": round(total("actual"))}
    for rule in ("R1", "R2"):
        changed = [r for r in results if r[rule + "_hit"]]
        out[rule] = {"total": round(total(rule)), "changed": len(changed),
                     "better": sum(1 for r in changed if r[rule] > r["actual"] + 1),
                     "worse": sum(1 for r in changed if r[rule] < r["actual"] - 1),
                     "delta": round(total(rule) - total("actual"))}
    return out


if __name__ == "__main__":
    import json
    import sys
    rows = run(sys.argv[1])
    print(json.dumps(summary(rows), indent=1))
    for r in rows:
        if r["R1_hit"] or r["R2_hit"]:
            print(f"{r['day']} {r['id']:<26} {r['reason']:<14} actual {r['actual']:>7.0f}  "
                  f"R1 {r['R1']:>7.0f}  R2 {r['R2']:>7.0f}  peak-after-cost {r['peak_gain']:>7.0f}")
