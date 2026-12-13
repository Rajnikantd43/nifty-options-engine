"""FII/DII next-day study FD1-FD4 (pre-registered in docs/STRATEGY_LAB.md, 2026-10-14).

    python -m research.fii_study

Signals from session D (Upstox FII/DII activity, intel source `institutional_flows`),
outcomes on D+1 (NIFTY gap and close-to-close from the 5m history). IS 2026-04..07,
OOS 2026-08-01..10-09. Bonferroni over 8 tests. Report only; nothing is adopted here.
"""

import csv
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

INTEL = Path(r"C:\NiftyData\intel")
INDEX = Path(r"C:\NiftyData\history\index")
IS_END, OOS_START, OOS_END = "2026-07-31", "2026-08-01", "2026-10-09"
ALPHA = 0.05 / 8
SEED, ROUNDS = 7, 4000


def flows():
    from intel.store import IntelStore
    out = defaultdict(dict)                    # day -> {(kind, segment): payload}
    for r in IntelStore(INTEL).read("institutional_flows"):
        p = r["payload"]
        out[p["session_date"]][(p["kind"], p["segment"])] = p
    return out


def nifty_daily():
    days = defaultdict(list)
    for path in sorted(INDEX.glob("NIFTY_5m_2026-*.csv")):
        with open(path, encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                clock = r["timestamp"][11:16]
                if "09:15" <= clock <= "15:25":
                    days[r["timestamp"][:10]].append(r)
    out = {}
    for day, rows in days.items():
        rows.sort(key=lambda r: r["timestamp"])
        if len(rows) >= 70 and rows[0]["timestamp"][11:16] == "09:15" and rows[-1]["timestamp"][11:16] == "15:25":
            out[day] = (float(rows[0]["open"]), float(rows[-1]["close"]))
    return dict(sorted(out.items()))


def signals(f):
    days = sorted(f)
    out = {}
    for i, d in enumerate(days):
        x = f[d]
        cash, dii = x.get(("FII", "NSE_EQ|CASH")), x.get(("DII", "NSE_EQ|CASH"))
        fut, opt = x.get(("FII", "NSE_FO|INDEX_FUTURES")), x.get(("FII", "NSE_FO|INDEX_OPTIONS"))
        prev = f[days[i - 1]] if i else {}
        pfut, popt = prev.get(("FII", "NSE_FO|INDEX_FUTURES")), prev.get(("FII", "NSE_FO|INDEX_OPTIONS"))
        s = {}
        if cash and cash.get("net_amount") is not None:
            s["FD1_fii_cash_net"] = cash["net_amount"]
            if dii and dii.get("net_amount") is not None:
                s["FD4_fii_plus_dii_cash"] = cash["net_amount"] + dii["net_amount"]

        def long_share(p):
            total = (p.get("total_long_contracts") or 0) + (p.get("total_short_contracts") or 0)
            return p["total_long_contracts"] / total if total else None

        def delta_proxy(p):
            return ((p.get("total_call_long_contracts") or 0) - (p.get("total_call_short_contracts") or 0)
                    - (p.get("total_put_long_contracts") or 0) + (p.get("total_put_short_contracts") or 0))

        if fut and pfut and long_share(fut) is not None and long_share(pfut) is not None:
            s["FD2_fii_fut_long_share_chg"] = long_share(fut) - long_share(pfut)
        if opt and popt:
            s["FD3_fii_opt_delta_chg"] = delta_proxy(opt) - delta_proxy(popt)
        out[d] = s
    return out


def rank(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0.0] * len(v)
    for k, i in enumerate(order):
        r[i] = float(k)
    return r


def spearman(x, y):
    if len(x) < 10 or len(set(x)) < 3 or len(set(y)) < 3:
        return None
    return statistics.correlation(rank(x), rank(y))


def boot_ci(x, y, level):
    rng = random.Random(SEED)
    n, vals = len(x), []
    for _ in range(ROUNDS):
        idx = [rng.randrange(n) for _ in range(n)]
        rho = spearman([x[i] for i in idx], [y[i] for i in idx])
        if rho is not None:
            vals.append(rho)
    vals.sort()
    lo = vals[int((1 - level) / 2 * len(vals))]
    hi = vals[int((1 + level) / 2 * len(vals)) - 1]
    return lo, hi


def evaluate(pairs, level):
    x, y = [p[0] for p in pairs], [p[1] for p in pairs]
    rho = spearman(x, y)
    signed = [(a, b) for a, b in pairs if a != 0 and b != 0]
    hit = sum((a > 0) == (b > 0) for a, b in signed) / len(signed) if signed else None
    ci = boot_ci(x, y, level) if rho is not None else (None, None)
    return {"n": len(pairs), "rho": rho, "ci": ci, "hit": hit}


def main():
    f, px = flows(), nifty_daily()
    sig = signals(f)
    trading = list(px)
    rows = []
    for d, s in sig.items():
        if d not in px:
            continue
        i = trading.index(d)
        if i + 1 >= len(trading):
            continue
        nxt = trading[i + 1]
        close_d, (open_n, close_n) = px[d][1], px[nxt]
        rows.append({"day": d, "next": nxt, **s, "gap": open_n - close_d, "cc": close_n - close_d})
    print(f"FII/DII study: {len(rows)} usable (D, D+1) pairs; flows {min(f)}..{max(f)}; "
          f"NIFTY days {trading[0]}..{trading[-1]}")
    level = 1 - ALPHA
    results = []
    for name in ("FD1_fii_cash_net", "FD2_fii_fut_long_share_chg", "FD3_fii_opt_delta_chg", "FD4_fii_plus_dii_cash"):
        for outcome in ("gap", "cc"):
            ins = [(r[name], r[outcome]) for r in rows if name in r and r["day"] <= IS_END]
            oos = [(r[name], r[outcome]) for r in rows if name in r and OOS_START <= r["day"] <= OOS_END]
            a = evaluate(ins, level)
            is_pass = a["rho"] is not None and a["ci"][0] is not None and (a["ci"][0] > 0 or a["ci"][1] < 0)
            line = (f"{name:28} -> {outcome:3} IS n={a['n']:3} rho {a['rho']:+.3f} "
                    f"CI{level:.1%} [{a['ci'][0]:+.3f},{a['ci'][1]:+.3f}] hit {a['hit']:.0%}") if a["rho"] is not None \
                else f"{name:28} -> {outcome:3} IS n={a['n']} insufficient"
            verdict = "IS FAIL"
            if is_pass:
                b = evaluate(oos, 0.95)
                same = b["rho"] is not None and (b["rho"] > 0) == (a["rho"] > 0)
                verdict = "PASS" if same and (b["hit"] or 0) > 0.55 else "OOS FAIL"
                line += f" | OOS n={b['n']} rho {b['rho']:+.3f} hit {b['hit']:.0%}"
            results.append((name, outcome, verdict))
            print(line + f" => {verdict}")
    return results


if __name__ == "__main__":
    main()
