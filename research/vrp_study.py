"""Round 9 (docs/STRATEGY_LAB.md, registered 2026-10-29 before running): defined-risk
premium selling held across sessions, on REAL expired NIFTY option prints.

    R9-IC-EXP       weekly iron condor, shorts at ATM +/- 1.0 x expected move, wings +200,
                    entry 15:05 bar close 4-7 calendar days before expiry, stop at 2 x credit
    R9-IC-EXP-HALF  same, shorts at ATM +/- 0.5 x expected move
    R9-IB-ON        overnight iron butterfly (short ATM straddle, wings +/-300),
                    15:05 bar close -> next session 09:20 bar close

    python -m research.vrp_study            in-sample only
    python -m research.vrp_study --oos      out-of-sample, only for variants that passed IS
"""

import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import date
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402
from research.option_sim import (  # noqa: E402
    IS_END, IS_START, OOS_END, charges, expiries, half, lot_size, price_at, series,
)

ENTRY_CLOCK, OVERNIGHT_EXIT = "15:05", "09:20"
CLOCKS = [f"{h:02d}:{m:02d}" for h in range(9, 16) for m in range(0, 60, 5) if "09:15" <= f"{h:02d}:{m:02d}" <= "15:25"]
MIN_TRADES, MIN_COVERAGE, VARIANTS_TESTED = 60, 0.95, 3
REPORT = HISTORY_DIR / "reports" / "round9_vrp.txt"
ASSESS = HISTORY_DIR / "assessments" / "round9_vrp.json"
OUT = []


def say(text=""):
    OUT.append(text)
    print(text)


@lru_cache(maxsize=1)
def index():
    nifty, vix = load_index("NIFTY"), load_index("VIX")
    return nifty, vix, sorted(nifty)


def bar_close(bars, clock):
    return next((b[4] for b in bars if b[0][11:16] == clock), None)


@lru_cache(maxsize=4096)
def marks(expiry, kind, strike):
    rows = series(expiry, kind, strike)
    return {ts[:16]: close for ts, close in rows} if rows else {}


def settings():
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    return load_settings()


def legs_for(variant, spot, em):
    atm = int(round(spot / 50.0) * 50)
    if variant == "R9-IB-ON":
        return [("CE", atm, -1), ("PE", atm, -1), ("CE", atm + 300, +1), ("PE", atm - 300, +1)]
    k = 1.0 if variant == "R9-IC-EXP" else 0.5
    off = max(50, int(round(k * em / 50.0) * 50))
    return [("CE", atm + off, -1), ("PE", atm - off, -1), ("CE", atm + off + 200, +1), ("PE", atm - off - 200, +1)]


def open_position(expiry, legs, day, clock, cfg, lot):
    fills, cost = [], 0.0
    for kind, strike, sign in legs:
        p = price_at(expiry, kind, strike, day, clock)
        if p is None:
            return None
        fill = max(p - half(p), 0.05) if sign < 0 else p + half(p)
        cost += charges(fill, lot, "SELL" if sign < 0 else "BUY", cfg)
        fills.append(fill)
    credit = sum(-sign * f for (_, _, sign), f in zip(legs, fills))
    return fills, credit, cost


def close_cost(expiry, legs, day, clock, cfg, lot):
    """Buy back shorts at ask, sell longs at bid. Returns (debit per unit, charges) or None."""
    debit, cost = 0.0, 0.0
    for kind, strike, sign in legs:
        p = price_at(expiry, kind, strike, day, clock)
        if p is None:
            return None
        fill = p + half(p) if sign < 0 else max(p - half(p), 0.05)
        cost += charges(fill, lot, "BUY" if sign < 0 else "SELL", cfg)
        debit += -sign * fill
    return debit, cost


def settle(legs, spot, cfg, lot):
    debit, cost = 0.0, 0.0
    for kind, strike, sign in legs:
        value = max(0.0, spot - strike) if kind == "CE" else max(0.0, strike - spot)
        if value > 0:
            cost += charges(value, lot, "BUY" if sign < 0 else "SELL", cfg)
        debit += -sign * value
    return debit, cost


def entry_days(variant, window):
    nifty, vix, days = index()
    by_expiry = {}
    for day in days:
        if not window[0] <= day <= window[1]:
            continue
        expiry = next((e for e in expiries() if e > day), None)
        if expiry is None or not (HISTORY_DIR / "options" / expiry / ".complete").exists():
            continue
        dte = (date.fromisoformat(expiry) - date.fromisoformat(day)).days
        if variant == "R9-IB-ON":
            yield day, expiry
        elif 4 <= dte <= 7 and expiry not in by_expiry:
            by_expiry[expiry] = day
            yield day, expiry


def simulate(variant, day, expiry, cfg, skips, coverage):
    nifty, vix, days = index()
    spot = bar_close(nifty[day], ENTRY_CLOCK)
    vx = bar_close(vix.get(day, []), ENTRY_CLOCK)
    if spot is None or vx is None:
        skips["no entry bar"] += 1
        return None
    cal = (date.fromisoformat(expiry) - date.fromisoformat(day)).days
    legs = legs_for(variant, spot, spot * vx / 100 * math.sqrt(cal / 365))
    lot = lot_size(expiry)
    opened = open_position(expiry, legs, day, ENTRY_CLOCK, cfg, lot)
    if opened is None:
        skips["unpriced entry"] += 1
        return None
    fills, credit, cost = opened
    width = 300 if variant == "R9-IB-ON" else 200
    max_loss = (width - credit) * lot
    if credit <= 0 or max_loss <= 0:
        skips["no credit"] += 1
        return None
    later = [d for d in days if day < d <= expiry]
    if variant == "R9-IB-ON":
        if not later:
            skips["no next session"] += 1
            return None
        exit_day = later[0]
        closed = close_cost(expiry, legs, exit_day, OVERNIGHT_EXIT, cfg, lot)
        if closed is None:
            skips["unpriced exit"] += 1
            return None
        debit, exit_cost, how = *closed, "OVERNIGHT"
    else:
        debit = exit_cost = None
        how = "EXPIRY"
        for d in later:
            for clock in CLOCKS:
                if d == expiry and clock >= "15:25":
                    break
                stamp = f"{d}T{clock}"
                values = [marks(expiry, k, s).get(stamp) for k, s, _ in legs]
                coverage["checks"] += 1
                if any(v is None for v in values):
                    coverage["missing"] += 1
                    continue
                mark = sum(-sign * v for (_, _, sign), v in zip(legs, values))
                if mark - credit >= 2 * credit:
                    closed = close_cost(expiry, legs, d, clock, cfg, lot)
                    if closed is not None:
                        debit, exit_cost = closed
                        how = "STOP"
                        break
            if how == "STOP":
                break
        if how == "EXPIRY":
            last = nifty.get(expiry)
            if not last:
                skips["no expiry close"] += 1
                return None
            debit, exit_cost = settle(legs, last[-1][4], cfg, lot)
    net = (credit - debit) * lot - cost - exit_cost
    return {"day": day, "expiry": expiry, "credit": round(credit, 2), "net": round(net, 2),
            "R": net / max_loss, "how": how, "legs": [[k, s, g] for k, s, g in legs]}


def bootstrap(values, level, rounds=10000, seed=20261029):
    import random
    rnd = random.Random(seed)
    means = sorted(statistics.fmean(rnd.choices(values, k=len(values))) for _ in range(rounds))
    tail = (1 - level) / 2
    return means[int(tail * rounds)], means[int((1 - tail) * rounds) - 1]


def run(variant, window, label, cfg):
    skips, coverage, trades = defaultdict(int), defaultdict(int), []
    for day, expiry in entry_days(variant, window):
        t = simulate(variant, day, expiry, cfg, skips, coverage)
        if t:
            trades.append(t)
    if len(trades) < 5:
        say(f"{variant} {label}: n={len(trades)} skips {dict(skips)}")
        return None
    r = [t["R"] for t in trades]
    lo, hi = bootstrap(r, 1 - 0.05 / VARIANTS_TESTED)
    cov = 1 - coverage["missing"] / coverage["checks"] if coverage["checks"] else 1.0
    wins = sum(t["net"] > 0 for t in trades)
    hows = defaultdict(int)
    for t in trades:
        hows[t["how"]] += 1
    worst = min(t["net"] for t in trades)
    passed = len(r) >= MIN_TRADES and statistics.fmean(r) > 0 and lo > 0 and cov >= MIN_COVERAGE
    say(f"{variant} {label}: n={len(r)} win {wins / len(r):.1%}  avg credit {statistics.fmean(t['credit'] for t in trades):.1f}  "
        f"avg net Rs {statistics.fmean(t['net'] for t in trades):+.0f}  total Rs {sum(t['net'] for t in trades):+,.0f}  "
        f"worst Rs {worst:+,.0f}  mean R {statistics.fmean(r):+.3f} [{lo:+.3f}, {hi:+.3f}] (98.3%)  "
        f"exits {dict(hows)}  mark coverage {cov:.1%}  skips {dict(skips)}  -> {'PASS' if passed else 'fail'}")
    by_year = defaultdict(list)
    for t in trades:
        by_year[t["day"][:4]].append(t["net"])
    say("   by year: " + ", ".join(f"{y}: n={len(v)} Rs {sum(v):+,.0f}" for y, v in sorted(by_year.items())))
    return {"n": len(r), "mean_R": statistics.fmean(r), "ci": [lo, hi], "coverage": cov, "pass": passed,
            "total": sum(t["net"] for t in trades), "worst": worst}


def main(argv):
    cfg = settings()
    variants = ("R9-IC-EXP", "R9-IC-EXP-HALF", "R9-IB-ON")
    record = json.loads(ASSESS.read_text(encoding="utf-8")) if ASSESS.exists() else {}
    if "--oos" in argv:
        say(f"ROUND 9 OUT-OF-SAMPLE {IS_END}..{OOS_END} (only IS passes, once)")
        for v in variants:
            if not record.get(v, {}).get("is", {}).get("pass"):
                say(f"{v}: refused, no IS pass on record")
            elif "oos" in record[v]:
                say(f"{v}: refused, OOS already run")
            else:
                record[v]["oos"] = run(v, ("2026-02-01", OOS_END), "OOS", cfg)
    elif "--rerun-after-data-fix" in argv:
        # 29 Oct: wing strikes were missing (research.download_wings). Same rules, strikes and
        # gates; the first IS result stays on record beside this one.
        say(f"ROUND 9 IN-SAMPLE RERUN after the wing-strike download (rules unchanged; first run kept)")
        for v in ("R9-IC-EXP", "R9-IC-EXP-HALF"):
            if "is_after_data_fix" in record.get(v, {}):
                say(f"{v}: data-fix rerun already on record (not rerun)")
                continue
            result = run(v, (IS_START, IS_END), "IS (after data fix)", cfg)
            record.setdefault(v, {})["is_after_data_fix"] = result
            record[v]["is"] = {**record[v].get("is", {}), "superseded_by_data_fix": True,
                               "pass": bool(result and result["pass"])}
    else:
        say(f"ROUND 9 IN-SAMPLE {IS_START}..{IS_END}: premium selling held across sessions, real option prints")
        for v in variants:
            if "is" in record.get(v, {}):
                say(f"{v}: IS already on record (not rerun): {record[v]['is']}")
                continue
            record.setdefault(v, {})["is"] = run(v, (IS_START, IS_END), "IS", cfg)
    ASSESS.parent.mkdir(parents=True, exist_ok=True)
    ASSESS.write_text(json.dumps(record, indent=1, default=str), encoding="utf-8")
    with REPORT.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(OUT) + "\n\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
