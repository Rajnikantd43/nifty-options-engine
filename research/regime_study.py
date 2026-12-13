"""VX1 and ER1, pre-registered in docs/STRATEGY_LAB.md (2026-10-17 22:15 IST). EXPLORATORY.

VX1: does realized/implied volatility at a decision bar predict realized/implied over
     the next 60 minutes? (prediction quality, index only)
ER1: does a signed session-efficiency gate improve the frozen engine's real-option
     trades? (decision quality, paired on identical engine opportunities)

Both use previously exposed data; neither can promote a strategy. Forward data from
2026-10-12 is never read (all windows end 2026-01-31, OOS only after an IS PASS).

    python -m research.regime_study            IS -> reports/regime_study_is.txt
"""

import csv
import math
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402
from research.evaluate import week_of  # noqa: E402
from research.manifest import fingerprint, record_assessment, write_manifest  # noqa: E402

STAGE = "regime_study_vx1_er1"
VX_START, ER_START, IS_END = "2022-01-03", "2024-10-01", "2026-01-31"
CAL_SPLIT = "2023-12-31"
ALPHA = 0.05 / 2
REPS, SEED, MIN_WEEKS = 10_000, 20261017, 30
DECISION_FROM, DECISION_UNTIL, LOOK, AHEAD = "10:15", "14:05", 12, 12
FAIR_Y = math.sqrt(2 / math.pi)
HURDLE_PTS = 9.0
GATE, GATE_SENSITIVITY = 0.40, (0.30, 0.50)
REAL_SPREAD_RATIO = 0.52
RULES = {"VX1": "D low > 0 (predictive); top mean Y low > 0.798 (economic); 97.5% weekly block",
         "ER1": "kept n>=80, weeks>=30, mean net>0, 97.5% weekly-block low>0"}
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def _quantile(sorted_values, q):
    return sorted_values[min(len(sorted_values) - 1, max(0, int(q * REPS)))]


def block_ci(rows, stat):
    """Weekly block bootstrap of stat(rows); (value, low, high, weeks)."""
    blocks = defaultdict(list)
    for row in rows:
        blocks[week_of(row["day"])].append(row)
    weeks = list(blocks.values())
    value = stat(rows)
    if len(weeks) < MIN_WEEKS:
        return value, float("nan"), float("nan"), len(weeks)
    rng = random.Random(SEED)
    sims = []
    for _ in range(REPS):
        sample = [r for b in rng.choices(weeks, k=len(weeks)) for r in b]
        try:
            sims.append(stat(sample))
        except (ZeroDivisionError, statistics.StatisticsError):
            continue
    sims.sort()
    return value, sims[int(ALPHA / 2 * len(sims))], sims[int((1 - ALPHA / 2) * len(sims)) - 1], len(weeks)


# ------------------------------------------------------------------ VX1
def vx1_rows(days, vix):
    rows, skipped = [], defaultdict(int)
    per_bar = math.sqrt(252 * 75)
    for day in days:
        if not (VX_START <= day.date <= IS_END):
            continue
        vbar = {b[0]: b[4] for b in vix.get(day.date, [])}
        closes = [b[4] for b in day.bars]
        for i, bar in enumerate(day.bars):
            clock = bar[0][11:16]
            if not (DECISION_FROM <= clock <= DECISION_UNTIL):
                continue
            if i < LOOK or i + AHEAD >= len(day.bars) or day.bars[i + AHEAD][0][11:16] > "15:05":
                skipped["insufficient bars"] += 1
                continue
            v = vbar.get(bar[0])
            if not v or v <= 0:
                skipped["missing VIX bar"] += 1
                continue
            iv = v / 100 / per_bar
            rets = [math.log(closes[j] / closes[j - 1]) for j in range(i - LOOK + 1, i + 1)]
            rv = math.sqrt(sum(r * r for r in rets) / LOOK)
            move = closes[i + AHEAD] - closes[i]
            rows.append({"day": day.date, "clock": clock, "x": rv / iv,
                         "y": abs(math.log(closes[i + AHEAD] / closes[i])) / (iv * math.sqrt(AHEAD)),
                         "b": abs(move) >= HURDLE_PTS})
    return rows, dict(skipped)


def run_vx1(days, vix):
    rows, skipped = vx1_rows(days, vix)
    xs = sorted(r["x"] for r in rows)
    lo_cut, hi_cut = xs[len(xs) // 3], xs[2 * len(xs) // 3]
    for r in rows:
        r["t"] = 0 if r["x"] < lo_cut else 2 if r["x"] >= hi_cut else 1
    say(f"VX1: {len(rows)} decision bars, {len({r['day'] for r in rows})} sessions; skipped {skipped}")
    say(f"   tercile cut points of X = RV/IV: {lo_cut:.3f}, {hi_cut:.3f}; overall mean Y {statistics.fmean(r['y'] for r in rows):.3f} "
        f"(normal-fair {FAIR_Y:.3f})")
    for t in range(3):
        ys = [r["y"] for r in rows if r["t"] == t]
        say(f"   tercile {t}: n {len(ys):>6}  mean Y {statistics.fmean(ys):.3f}  median {statistics.median(ys):.3f}  "
            f"P(|move60|>={HURDLE_PTS:.0f}) {sum(r['b'] for r in rows if r['t'] == t) / len(ys):.1%}")

    def diff(sample):
        top = [r["y"] for r in sample if r["t"] == 2]
        bot = [r["y"] for r in sample if r["t"] == 0]
        return statistics.fmean(top) - statistics.fmean(bot)

    d, dlo, dhi, weeks = block_ci(rows, diff)
    top_rows = [r for r in rows if r["t"] == 2]
    m, mlo, mhi, _ = block_ci(top_rows, lambda s: statistics.fmean(r["y"] for r in s))
    say(f"   D = top - bottom mean Y: {d:+.3f} [{dlo:+.3f}, {dhi:+.3f}] ({weeks} weeks)")
    say(f"   top-tercile mean Y: {m:.3f} [{mlo:.3f}, {mhi:.3f}] vs fair {FAIR_Y:.3f}")
    predictive = dlo > 0
    economic = predictive and mlo > FAIR_Y
    # Descriptive calibration: tercile base rates fitted on the first half, Brier on the second.
    fit = [r for r in rows if r["day"] <= CAL_SPLIT]
    test = [r for r in rows if r["day"] > CAL_SPLIT]
    rate = {t: statistics.fmean(r["b"] for r in fit if r["t"] == t) for t in range(3)}
    base = statistics.fmean(r["b"] for r in fit)
    brier = statistics.fmean((rate[r["t"]] - r["b"]) ** 2 for r in test)
    clim = statistics.fmean((base - r["b"]) ** 2 for r in test)
    say(f"   calibration (fit <= {CAL_SPLIT}, score after): tercile P(>= {HURDLE_PTS:.0f} pts) "
        + ", ".join(f"{rate[t]:.1%}" for t in range(3))
        + f"; Brier {brier:.4f} vs climatology {clim:.4f} (skill {1 - brier / clim:+.3f})")
    for year in sorted({r["day"][:4] for r in rows}):
        ys = {t: [r["y"] for r in rows if r["day"][:4] == year and r["t"] == t] for t in (0, 2)}
        if ys[0] and ys[2]:
            say(f"   {year}: top {statistics.fmean(ys[2]):.3f} (n {len(ys[2])}) vs bottom {statistics.fmean(ys[0]):.3f} (n {len(ys[0])})")
    for lo, hi in (("10:15", "11:30"), ("11:35", "12:55"), ("13:00", "14:05")):
        ys = {t: [r["y"] for r in rows if lo <= r["clock"] <= hi and r["t"] == t] for t in (0, 2)}
        say(f"   {lo}-{hi}: top {statistics.fmean(ys[2]):.3f} vs bottom {statistics.fmean(ys[0]):.3f}")
    say(f"   VERDICT VX1: predictive {'PASS' if predictive else 'FAIL'}; economic {'PASS' if economic else 'FAIL'} (EXPLORATORY)")
    return predictive, economic


# ------------------------------------------------------------------ ER1
def _half(p):
    return max(0.05, 0.0025 * p)


def signed_efficiency(day, opened, direction):
    bars = [b for b in day.bars if b[0][11:16] <= _minus5(opened)]
    if len(bars) < 3:
        return None
    path = abs(bars[0][4] - bars[0][1]) + sum(abs(bars[i][4] - bars[i - 1][4]) for i in range(1, len(bars)))
    if path <= 0:
        return None
    sign = 1 if direction == "CALL" else -1
    return sign * (bars[-1][4] - bars[0][1]) / path


def _minus5(clock):
    h, m = int(clock[:2]), int(clock[3:5])
    total = h * 60 + m - 5
    return f"{total // 60:02d}:{total % 60:02d}"


def run_er1(days):
    by_day = {d.date: d for d in days}
    path = HISTORY_DIR / "backtests" / "baseline_20261013.csv"
    with open(path, encoding="utf-8") as handle:
        trades = [t for t in csv.DictReader(handle) if ER_START <= t["day"] <= IS_END]
    rows, excluded = [], 0
    for t in trades:
        day = by_day.get(t["day"])
        s = signed_efficiency(day, t["opened"], t["direction"]) if day else None
        if s is None:
            excluded += 1
            continue
        units = int(t["lots"]) * int(t["lot_size"])
        spread_cost = units * (_half(float(t["entry_premium"])) + _half(float(t["exit_premium"])))
        net = float(t["net"])
        rows.append({"day": t["day"], "s": s, "net": net, "dbl": net - float(t["charges"]) - spread_cost,
                     "real": net + (1 - REAL_SPREAD_RATIO) * spread_cost})
    say(f"ER1: {len(trades)} engine IS trades, {len(rows)} evaluable, {excluded} excluded (< 3 closed bars or no session)")
    mean = lambda s, k="net": statistics.fmean(r[k] for r in s)  # noqa: E731
    allm, alo, ahi, aw = block_ci(rows, mean)
    say(f"   ungated engine: n {len(rows)}  mean net Rs {allm:+,.0f} [{alo:+,.0f}, {ahi:+,.0f}] ({aw} weeks)  total Rs {sum(r['net'] for r in rows):+,.0f}")
    verdict = False
    for gate in (GATE, *GATE_SENSITIVITY):
        kept = [r for r in rows if r["s"] >= gate]
        dropped = [r for r in rows if r["s"] < gate]
        tag = "REGISTERED" if gate == GATE else "sensitivity"
        if len(kept) < 5:
            say(f"   gate {gate:.2f} ({tag}): kept {len(kept)} - too few")
            continue
        m, lo, hi, w = block_ci(kept, mean)
        say(f"   gate {gate:.2f} ({tag}): kept {len(kept)} ({w} weeks)  mean net Rs {m:+,.0f} [{lo:+,.0f}, {hi:+,.0f}]  "
            f"win {sum(r['net'] > 0 for r in kept) / len(kept):.0%}  total Rs {sum(r['net'] for r in kept):+,.0f}; "
            f"dropped {len(dropped)} mean Rs {mean(dropped):+,.0f}")
        if gate == GATE:
            verdict = len(kept) >= 80 and w >= MIN_WEEKS and m > 0 and lo > 0
            paired = [dict(r, g=r["s"] >= gate) for r in rows]

            def gap(sample):
                k = [r["net"] for r in sample if r["g"]]
                d = [r["net"] for r in sample if not r["g"]]
                return statistics.fmean(k) - statistics.fmean(d)
            g, glo, ghi, _ = block_ci(paired, gap)
            say(f"      kept - dropped mean: Rs {g:+,.0f} [{glo:+,.0f}, {ghi:+,.0f}] (descriptive)")
            say(f"      doubled costs: kept mean Rs {mean(kept, 'dbl'):+,.0f}; real-spread sensitivity: kept mean Rs "
                f"{mean(kept, 'real'):+,.0f}, ungated Rs {mean(rows, 'real'):+,.0f}")
    say(f"   NO_TRADE baseline: Rs 0. VERDICT ER1: {'PASS' if verdict else 'FAIL'} (EXPLORATORY, post-hoc)")
    return verdict


def main(argv=None) -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    from research.screen import build_days
    settings = load_settings()
    constants = dict(look=LOOK, ahead=AHEAD, window=[DECISION_FROM, DECISION_UNTIL], gate=GATE, alpha=ALPHA,
                     reps=REPS, seed=SEED, hurdle=HURDLE_PTS, real_spread_ratio=REAL_SPREAD_RATIO)
    prints = {k: fingerprint(STAGE, k, settings, [VX_START if k == "VX1" else ER_START, IS_END], RULES[k], constants)
              for k in RULES}
    run_id = write_manifest(STAGE, settings, {"is_end": IS_END, **constants}, prints)
    days = build_days()
    say(f"REGIME STUDY VX1 / ER1 - IS only, EXPLORATORY (pre-registered 2026-10-17 22:15 IST); "
        f"Bonferroni k=2, {1 - ALPHA:.1%} weekly-block intervals")
    vx_pred, vx_econ = run_vx1(days, load_index("VIX"))
    er = run_er1(days)
    results = {"VX1": bool(vx_pred and vx_econ), "ER1": bool(er)}
    record_assessment(STAGE, results, prints, run_id, {"vx1_predictive": vx_pred, "vx1_economic": vx_econ})
    say(f"Assessments recorded: {results}")
    (HISTORY_DIR / "reports" / "regime_study_is.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
