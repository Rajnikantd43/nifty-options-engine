"""FD5: FII index-futures positioning extreme -> next-day NIFTY volatility (pre-registered
in docs/STRATEGY_LAB.md, 2026-10-14). Report only.

    python -m research.fii_positioning_study
"""

import csv
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.fii_study import INDEX, IS_END, OOS_END, OOS_START, flows, spearman  # noqa: E402

ALPHA = 0.05 / 3
SEED, ROUNDS = 11, 4000


def nifty_ohlc():
    days = defaultdict(list)
    for path in sorted(INDEX.glob("NIFTY_5m_2026-*.csv")):
        with open(path, encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                if "09:15" <= r["timestamp"][11:16] <= "15:25":
                    days[r["timestamp"][:10]].append(r)
    out = {}
    for day, rows in days.items():
        rows.sort(key=lambda r: r["timestamp"])
        if len(rows) >= 70 and rows[0]["timestamp"][11:16] == "09:15" and rows[-1]["timestamp"][11:16] == "15:25":
            out[day] = (float(rows[0]["open"]), max(float(r["high"]) for r in rows),
                        min(float(r["low"]) for r in rows), float(rows[-1]["close"]))
    return dict(sorted(out.items()))


def long_share(f):
    out = {}
    for day, x in f.items():
        p = x.get(("FII", "NSE_FO|INDEX_FUTURES"))
        if p:
            total = (p.get("total_long_contracts") or 0) + (p.get("total_short_contracts") or 0)
            if total:
                out[day] = p["total_long_contracts"] / total
    return out


def boot(values_fn, n, level):
    rng = random.Random(SEED)
    vals = []
    for _ in range(ROUNDS):
        idx = [rng.randrange(n) for _ in range(n)]
        v = values_fn(idx)
        if v is not None:
            vals.append(v)
    vals.sort()
    return vals[int((1 - level) / 2 * len(vals))], vals[int((1 + level) / 2 * len(vals)) - 1]


def main():
    share, px = long_share(flows()), nifty_ohlc()
    days = list(px)
    rows = []
    for d, s in share.items():
        if d not in px or days.index(d) + 1 >= len(days):
            continue
        n = days[days.index(d) + 1]
        o, h, l, c = px[n]
        prev_close = px[d][3]
        rows.append({"day": d, "share": s, "own_range": px[d][1] - px[d][2],
                     "range": h - l, "abs_cc": abs(c - prev_close), "cc": c - prev_close})
    ins = [r for r in rows if r["day"] <= IS_END]
    oos = [r for r in rows if OOS_START <= r["day"] <= OOS_END]
    cut = sorted(r["share"] for r in ins)[len(ins) // 3]
    print(f"FD5: {len(rows)} pairs; IS {len(ins)} / OOS {len(oos)}; long share IS range "
          f"{min(r['share'] for r in ins):.1%}..{max(r['share'] for r in ins):.1%}; extreme cut (IS bottom tercile) < {cut:.1%}")
    rho_conf = spearman([r["share"] for r in ins], [r["own_range"] for r in ins])
    print(f"Confound check (IS): rho(share, same-day range) = {rho_conf:+.3f}")
    level = 1 - ALPHA
    results = {}
    for outcome in ("range", "abs_cc", "cc"):
        x, y = [r["share"] for r in ins], [r[outcome] for r in ins]
        rho = spearman(x, y)
        lo, hi = boot(lambda idx: spearman([x[i] for i in idx], [y[i] for i in idx]), len(x), level)
        ext = [r[outcome] for r in ins if r["share"] < cut]
        rest = [r[outcome] for r in ins if r["share"] >= cut]
        diff = statistics.fmean(ext) - statistics.fmean(rest)
        is_pass = hi < 0                      # expected direction is negative for all three
        line = (f"{outcome:6} IS rho {rho:+.3f} CI{level:.1%} [{lo:+.3f},{hi:+.3f}] | extreme-rest "
                f"{diff:+.1f} pts (extreme n={len(ext)}, mean {statistics.fmean(ext):.1f})")
        verdict = "IS FAIL"
        if is_pass:
            xo, yo = [r["share"] for r in oos], [r[outcome] for r in oos]
            rho_o = spearman(xo, yo)
            eo = [r[outcome] for r in oos if r["share"] < cut]
            ro = [r[outcome] for r in oos if r["share"] >= cut]
            diff_o = statistics.fmean(eo) - statistics.fmean(ro) if eo and ro else None
            verdict = "PASS" if rho_o is not None and rho_o < 0 and diff_o is not None and diff_o > 0 else "OOS FAIL"
            line += f" | OOS rho {rho_o:+.3f}, extreme-rest {diff_o:+.1f} (extreme n={len(eo)})"
        results[outcome] = verdict
        print(line + f" => {verdict}")
    return results


if __name__ == "__main__":
    main()
