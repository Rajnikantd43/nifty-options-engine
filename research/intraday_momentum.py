"""Study M2 (docs/STRATEGY_LAB.md, registered 2026-10-29 before running): does NIFTY's
return earlier in the day predict the last 30 minutes (Gao et al. 2018; Baltussen,
Da, Lammers & Martens 2021, dealer gamma hedging)? Index bars only, as of each close.

    python -m research.intraday_momentum           in-sample
    python -m research.intraday_momentum --oos     out-of-sample (only after an IS pass)
"""

import json
import math
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402

IS_WINDOW, OOS_WINDOW = ("2022-01-01", "2024-12-31"), ("2025-01-01", "2026-07-31")
FUT_COST, OPT_COST, T_PASS = 2.0, 4.5, 2.24
ASSESS = HISTORY_DIR / "assessments" / "study_m2_intraday_momentum.json"
REPORT = HISTORY_DIR / "reports" / "study_m2_intraday_momentum.txt"
OUT = []


def say(text=""):
    OUT.append(text)
    print(text)


def close_at(bars, clock):
    return next((b[4] for b in bars if b[0][11:16] == clock), None)


def expiry_days(days):
    """Weekly expiry = last trading day on or before the expiry weekday of that week
    (Thursday; Tuesday from Sep 2025); recorded expiries where available."""
    listed = set()
    path = HISTORY_DIR / "options" / "expiries.json"
    if path.exists():
        listed = set(json.loads(path.read_text(encoding="utf-8")))
    trading = set(days)
    out = set(d for d in listed if d in trading)
    for d in days:
        day = date.fromisoformat(d)
        if listed and d >= min(listed):
            continue
        target = day + timedelta(days=(3 - day.weekday()) % 7)          # that week's Thursday
        while target.isoformat() not in trading and target > day - timedelta(days=7):
            target -= timedelta(days=1)
        if target.isoformat() == d:
            out.add(d)
    return out


def rows(window):
    nifty = load_index("NIFTY")
    days = sorted(nifty)
    expiry = expiry_days(days)
    out = []
    for prev, day in zip(days, days[1:]):
        if not window[0] <= day <= window[1]:
            continue
        bars = sorted(nifty[day])
        pc = nifty[prev][-1][4] if nifty[prev] else None
        c1500, c0945, last = close_at(bars, "15:00"), close_at(bars, "09:45"), close_at(bars, "15:25")
        if None in (pc, c1500, c0945, last):
            continue
        out.append({"day": day, "ROD": (c1500 - pc) / pc * 100, "FH": (c0945 - pc) / pc * 100,
                    "LH_pts": last - c1500, "LH": (last - c1500) / c1500 * 100, "expiry": day in expiry})
    return out


def ols(x, y):
    n = len(x)
    mx, my = statistics.fmean(x), statistics.fmean(y)
    sxx = sum((a - mx) ** 2 for a in x)
    beta = sum((a - mx) * (b - my) for a, b in zip(x, y)) / sxx
    resid = [b - my - beta * (a - mx) for a, b in zip(x, y)]
    se = math.sqrt(sum(r * r for r in resid) / (n - 2) / sxx)
    r2 = 1 - sum(r * r for r in resid) / sum((b - my) ** 2 for b in y)
    return beta, beta / se, r2


def evaluate(data, signal, label):
    x, y = [r[signal] for r in data], [r["LH"] for r in data]
    beta, t, r2 = ols(x, y)
    signed = [math.copysign(1, r[signal]) * r["LH_pts"] for r in data if r[signal] != 0]
    hit = sum(s > 0 for s in signed) / len(signed)
    sd = statistics.stdev(signed)
    say(f"  {label:34s} n={len(data):4d} slope {beta:+.4f} t {t:+.2f} R2 {r2:.4f} | follow-sign hit {hit:.1%} "
        f"mean {statistics.fmean(signed):+.2f} pts (se {sd / math.sqrt(len(signed)):.2f}) | "
        f"net futures {statistics.fmean(signed) - FUT_COST:+.2f}, option {statistics.fmean(signed) - OPT_COST:+.2f}")
    return {"n": len(data), "slope": beta, "t": t, "r2": r2, "hit": hit, "mean_pts": statistics.fmean(signed)}


def study(window, label):
    data = rows(window)
    say(f"{label} {window[0]}..{window[1]}: {len(data)} sessions, {sum(r['expiry'] for r in data)} expiry days")
    result = {}
    for signal in ("ROD", "FH"):
        result[signal] = evaluate(data, signal, f"{signal} all days")
        evaluate([r for r in data if r["expiry"]], signal, f"{signal} expiry days")
        evaluate([r for r in data if not r["expiry"]], signal, f"{signal} non-expiry days")
        cut = sorted(abs(r[signal]) for r in data)[2 * len(data) // 3]
        evaluate([r for r in data if abs(r[signal]) >= cut], signal, f"{signal} top tercile |signal|")
        r = result[signal]
        r["pass"] = r["slope"] > 0 and r["t"] >= T_PASS and r["mean_pts"] > FUT_COST
    return result


def main(argv):
    record = json.loads(ASSESS.read_text(encoding="utf-8")) if ASSESS.exists() else {}
    if "--oos" in argv:
        passed = [s for s in ("ROD", "FH") if record.get("is", {}).get(s, {}).get("pass")]
        if not passed or "oos" in record:
            say("Refused: no IS pass on record, or OOS already run.")
        else:
            record["oos"] = study(OOS_WINDOW, "M2 OUT-OF-SAMPLE")
    elif "is" in record:
        say("IS already on record (not rerun).")
    else:
        record["is"] = study(IS_WINDOW, "M2 IN-SAMPLE")
        say("Verdict: " + ", ".join(f"{s} {'PASS' if v['pass'] else 'fail'}" for s, v in record["is"].items()))
    ASSESS.parent.mkdir(parents=True, exist_ok=True)
    ASSESS.write_text(json.dumps(record, indent=1), encoding="utf-8")
    with REPORT.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(OUT) + "\n\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
