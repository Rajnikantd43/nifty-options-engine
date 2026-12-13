"""Study M1 (docs/STRATEGY_LAB.md, registered 2026-10-29 before running): big ATM
option moves, their lookalikes, and whether combined weak signals predict them.

Every value is as of the decision bar's close; the label and the fixed trade use
only later bars. Real expired option prints (no print older than 10 minutes is a
fill), modelled half-spread and statutory charges on the fixed trade.

30 Oct (review R5), version M1-v2: the post-entry path needs a quote at most 10
minutes old at every 5-minute step of the horizon; otherwise the decision is
UNPRICED (censored, counted by reason) instead of being given an exit at the entry
price or at an old quote, and it gets no BIG label either. The original M1 report
(study_m1_moves.txt) is kept as written; v2 writes study_m1_moves_v2.txt.

    python -m research.move_study           in-sample (A-D)
"""

import csv
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from research.download_history import HISTORY_DIR  # noqa: E402
from research.factory import execute  # noqa: E402
from research.option_sim import IS_END, IS_START, charges, expiry_for, half, lot_size, price_at  # noqa: E402

DECISIONS = [f"{h:02d}:{m:02d}" for h in range(9, 14) for m in (0, 15, 30, 45) if "09:30" <= f"{h:02d}:{m:02d}" <= "13:30"]
HORIZON, BIG, TARGET, STOP = 120, 1.40, 1.40, 0.75
NEAR = 3
ROLL_DAYS = 3
MAX_QUOTE_AGE = 10                 # minutes; the same freshness rule as an entry fill
VERSION = "M1-v2-2026-10-30"
REPORT = HISTORY_DIR / "reports" / "study_m1_moves_v2.txt"
OUT = []


def say(text=""):
    OUT.append(text)
    print(text)


def clock_add(clock, minutes):
    h, m = divmod(int(clock[:2]) * 60 + int(clock[3:]) + minutes, 60)
    return f"{h:02d}:{m:02d}"


@lru_cache(maxsize=8192)
def contract(expiry, kind, strike):
    """ts16 -> (close, oi)."""
    path = HISTORY_DIR / "options" / expiry / f"{kind}_{strike}.csv"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as handle:
        return {r["timestamp"][:16]: (float(r["close"]), float(r["oi"] or 0)) for r in csv.DictReader(handle)}


@lru_cache(maxsize=1)
def futures():
    folder = HISTORY_DIR / "futures"
    out = {}
    for path in sorted(folder.glob("NIFTY_FUT_*.csv")):
        expiry = path.stem.split("_")[-1]
        with path.open(encoding="utf-8") as handle:
            out[expiry] = {r["timestamp"][:16]: (float(r["close"]), float(r["oi"] or 0)) for r in csv.DictReader(handle)}
    return out


def front(day):
    floor = (date.fromisoformat(day) + timedelta(days=ROLL_DAYS)).isoformat()
    return next((e for e in sorted(futures()) if e >= floor), None)


def oi_sum(expiry, kind, strikes, stamp):
    total, seen = 0.0, 0
    for s in strikes:
        row = contract(expiry, kind, s).get(stamp)
        if row and row[1] > 0:
            total += row[1]
            seen += 1
    return total if seen == len(strikes) else None


def chain_features(expiry, atm, day, clock):
    strikes = [atm + 50 * k for k in range(-NEAR, NEAR + 1)]
    now, before = f"{day}T{clock}", f"{day}T{clock_add(clock, -30)}"
    ce, pe = oi_sum(expiry, "CE", strikes, now), oi_sum(expiry, "PE", strikes, now)
    ce0, pe0 = oi_sum(expiry, "CE", strikes, before), oi_sum(expiry, "PE", strikes, before)
    f = {}
    if ce and pe:
        f["pcr_near"] = pe / ce
        if ce0 and pe0:
            f["pcr_near_chg"] = pe / ce - pe0 / ce0
            f["ce_oi_chg_pct"] = (ce - ce0) / ce0 * 100
            f["pe_oi_chg_pct"] = (pe - pe0) / pe0 * 100
    return f


def futures_features(day, clock, atr):
    e = front(day)
    if not e or atr <= 0:
        return {}
    rows = futures()[e]
    now, before = rows.get(f"{day}T{clock}"), rows.get(f"{day}T{clock_add(clock, -30)}")
    if not now or not before or before[1] <= 0:
        return {}
    return {"fut_oi_chg_pct": (now[1] - before[1]) / before[1] * 100, "fut_ret_atr": (now[0] - before[0]) / atr}


def fixed_trade(expiry, kind, strike, day, clock, cfg):
    """None without an entry print; {"unpriced": reason, "p0"} when the post-entry path has
    a quote gap over MAX_QUOTE_AGE (a stop/target touch could be hidden, or the exit would
    use an old price); else the priced trade and its BIG label."""
    p0 = price_at(expiry, kind, strike, day, clock)
    if p0 is None:
        return None
    rows = contract(expiry, kind, strike)
    # Ages are measured from the entry print actually used (it may be up to 10 min old).
    entry_age = next((back for back in range(MAX_QUOTE_AGE + 1)
                      if f"{day}T{clock_add(clock, -back)}" in rows), None)
    if entry_age is None:
        return {"unpriced": "ENTRY_QUOTE_TIME_UNKNOWN", "p0": p0}
    peak, exit_price, last, seen, steps = p0, None, None, -entry_age, 0
    for step in range(5, HORIZON + 5, 5):
        clk = clock_add(clock, step)
        if clk > "15:25":
            break
        steps += 1
        row = rows.get(f"{day}T{clk}")
        if row is None:
            if step - seen > MAX_QUOTE_AGE:
                return {"unpriced": "NO_POST_ENTRY_QUOTE" if last is None else "PATH_GAP", "p0": p0}
            continue
        seen, last = step, row[0]
        peak = max(peak, last)
        if exit_price is None and (last >= TARGET * p0 or last <= STOP * p0):
            exit_price = last
    if last is None:
        return {"unpriced": "NO_POST_ENTRY_QUOTE", "p0": p0}
    lot = lot_size(expiry)
    fill_in = p0 + half(p0)
    exit_price = last if exit_price is None else exit_price
    fill_out = max(exit_price - half(exit_price), 0.05)
    net = (fill_out - fill_in) * lot - charges(fill_in, lot, "BUY", cfg) - charges(fill_out, lot, "SELL", cfg)
    return {"big": peak >= BIG * p0, "net": net, "R": net / ((1 - STOP) * p0 * lot), "p0": p0}


def build(window, cfg, censored=None):
    """Priced decisions; unpriced ones are counted in `censored` by (side, reason, clock)."""
    market = execute.market()
    rows, censored = [], (defaultdict(int) if censored is None else censored)
    for key, (day, feats) in sorted(market.items()):
        if not window[0] <= key <= window[1] or date.fromisoformat(key).weekday() >= 5:
            continue
        expiry = expiry_for(key)
        if expiry is None or not (HISTORY_DIR / "options" / expiry / ".complete").exists():
            continue
        for clock in DECISIONS:
            i = day.index_of(clock)
            if i is None:
                continue
            spot, atr = day.bars[i][4], day.atr[i]
            atm = int(round(spot / 50.0) * 50)
            base = {k: v for k, v in feats[i].items() if v is not None}
            low, high = min(b[3] for b in day.bars[:i + 1]), max(b[2] for b in day.bars[:i + 1])
            if atr > 0:
                base["dist_day_low_atr"] = (spot - low) / atr
                base["dist_day_high_atr"] = (high - spot) / atr
            base.update(chain_features(expiry, atm, key, clock))
            base.update(futures_features(key, clock, atr))
            for kind in ("CE", "PE"):
                trade = fixed_trade(expiry, kind, atm, key, clock, cfg)
                if trade is None:
                    continue
                if "unpriced" in trade:
                    censored[(kind, trade["unpriced"], clock)] += 1
                    continue
                before = price_at(expiry, kind, atm, key, clock_add(clock, -30))
                f = dict(base)
                if before:
                    f["opt_ret_30m_pct"] = (trade["p0"] - before) / before * 100
                rows.append({"day": key, "clock": clock, "side": kind, "features": f, **trade})
    return rows


def cluster_ci(rows, field="R", reps=4000, seed=29, level=0.95):
    by_day = defaultdict(list)
    for r in rows:
        by_day[r["day"]].append(r[field])
    days = list(by_day)
    if len(days) < 5:
        return None, None
    rnd = random.Random(seed)
    means = []
    for _ in range(reps):
        sample = [x for d in rnd.choices(days, k=len(days)) for x in by_day[d]]
        means.append(statistics.fmean(sample))
    means.sort()
    tail = (1 - level) / 2
    return means[int(tail * reps)], means[int((1 - tail) * reps) - 1]


def describe(rows, label):
    if not rows:
        say(f"   {label}: n=0")
        return
    lo, hi = cluster_ci(rows)
    big = sum(r["big"] for r in rows) / len(rows)
    ci = "n/a" if lo is None else f"[{lo:+.3f}, {hi:+.3f}]"
    say(f"   {label}: n={len(rows)} days={len({r['day'] for r in rows})} BIG {big:.1%}  "
        f"mean R {statistics.fmean(r['R'] for r in rows):+.3f} {ci}  mean Rs {statistics.fmean(r['net'] for r in rows):+.0f}")


def quintiles(rows, names):
    cells = 0
    lines = []
    for name in names:
        have = [r for r in rows if name in r["features"]]
        if len(have) < 500:
            continue
        values = sorted(r["features"][name] for r in have)
        cuts = [values[len(values) * q // 5] for q in (1, 2, 3, 4)]
        bins = defaultdict(list)
        for r in have:
            bins[sum(r["features"][name] >= c for c in cuts)].append(r)
        parts = []
        for b in range(5):
            group = bins[b]
            cells += 1
            parts.append(f"Q{b + 1} BIG {sum(x['big'] for x in group) / len(group):5.1%} R {statistics.fmean(x['R'] for x in group):+.3f}")
        lines.append(f"   {name:20s} " + " | ".join(parts))
    return lines, cells


def lookalike(r):
    f = r["features"]
    need = ("dist_day_low_atr", "fut_ret_atr", "fut_oi_chg_pct", "ce_oi_chg_pct", "pcr_near_chg")
    return (r["side"] == "CE" and all(k in f for k in need) and f["dist_day_low_atr"] <= 1.0
            and f["fut_ret_atr"] > 0 and f["fut_oi_chg_pct"] < 0 and f["ce_oi_chg_pct"] < 0 and f["pcr_near_chg"] > 0)


def logistic_walk_forward(rows, names, l2=1.0, iters=300, lr=0.1):
    """Out-of-fold probabilities: each month scored by a model fit on earlier months only."""
    months = sorted({r["day"][:7] for r in rows})
    scored = []
    for month in months[6:]:
        train = [r for r in rows if r["day"][:7] < month]
        test = [r for r in rows if r["day"][:7] == month]
        X = np.array([[r["features"].get(n, np.nan) for n in names] for r in train], dtype=float)
        mean, std = np.nanmean(X, axis=0), np.nanstd(X, axis=0) + 1e-9
        X = np.nan_to_num((X - mean) / std)
        X = np.clip(X, -5, 5)
        y = np.array([r["big"] for r in train], dtype=float)
        w, b = np.zeros(len(names)), math.log(max(y.mean(), 1e-3) / max(1 - y.mean(), 1e-3))
        for _ in range(iters):
            p = 1 / (1 + np.exp(-(X @ w + b)))
            w -= lr * (X.T @ (p - y) / len(y) + l2 * w / len(y))
            b -= lr * float(np.mean(p - y))
        T = np.array([[r["features"].get(n, np.nan) for n in names] for r in test], dtype=float)
        T = np.clip(np.nan_to_num((T - mean) / std), -5, 5)
        for r, p in zip(test, 1 / (1 + np.exp(-(T @ w + b)))):
            scored.append((float(p), r))
    return scored


def main(argv):
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    cfg = load_settings()
    censored = defaultdict(int)
    rows = build((IS_START, IS_END), cfg, censored)
    names = sorted({k for r in rows for k in r["features"]})
    say(f"STUDY {VERSION} IN-SAMPLE {IS_START}..{IS_END}: {len(rows)} priced decisions on "
        f"{len({r['day'] for r in rows})} sessions; BIG = +{BIG - 1:.0%} within {HORIZON} min; fixed trade "
        f"+40% / -25% / {HORIZON} min, ask in, bid out, charges")
    say(f"Corrected 30 Oct (review R5): every 5-minute step needs a quote at most {MAX_QUOTE_AGE} min old, "
        "else UNPRICED. The original M1 report is unchanged.")
    for side in ("CE", "PE"):
        priced = sum(r["side"] == side for r in rows)
        lost = {reason: sum(n for (s, why, _), n in censored.items() if s == side and why == reason)
                for reason in ("NO_POST_ENTRY_QUOTE", "PATH_GAP", "ENTRY_QUOTE_TIME_UNKNOWN")}
        total = priced + sum(lost.values())
        late = sum(n for (s, _, c), n in censored.items() if s == side and c >= "12:30")
        say(f"  {side}: priced {priced} of {total} entries ({priced / max(total, 1):.1%}); unpriced "
            + ", ".join(f"{k} {v}" for k, v in lost.items())
            + f"; unpriced from 12:30 on: {late} (missingness may not be random: results describe priced paths only)")
    say("(A) base rates")
    for side in ("CE", "PE"):
        describe([r for r in rows if r["side"] == side], f"{side} all decisions")
    say("(B) quintiles per feature (descriptive; Bonferroni applies before any claim)")
    for side in ("CE", "PE"):
        lines, cells = quintiles([r for r in rows if r["side"] == side], names)
        say(f"  {side} ({cells} cells; a single cell needs p < {0.05 / max(cells, 1):.5f})")
        for line in lines:
            say(line)
    say("(C) 28-Oct lookalike (CE): near session low, futures up with OI down, near-ATM CE OI falling, PCR rising")
    look = [r for r in rows if lookalike(r)]
    describe(look, "lookalike")
    describe([r for r in rows if r["side"] == "CE" and not lookalike(r)], "CE other")
    say("(D) combined weak-signal model (L2 logistic, walk-forward by month, out-of-fold)")
    for side in ("CE", "PE"):
        part = [r for r in rows if r["side"] == side]
        scored = logistic_walk_forward(part, names)
        if not scored:
            continue
        ys = [r["big"] for _, r in scored]
        base = statistics.fmean(ys)
        brier = statistics.fmean((p - y) ** 2 for (p, _), y in zip(scored, ys))
        clim = statistics.fmean((base - y) ** 2 for y in ys)
        say(f"  {side}: out-of-fold n={len(scored)} Brier {brier:.4f} vs base-rate {clim:.4f} (skill {1 - brier / clim:+.3f})")
        scored.sort(key=lambda x: x[0], reverse=True)
        k = max(1, len(scored) // 10)
        describe([r for _, r in scored[:k]], f"{side} top decile")
        describe([r for _, r in scored[k:]], f"{side} rest")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with REPORT.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(OUT) + "\n\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
