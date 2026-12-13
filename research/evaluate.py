"""Phase 4: judge backtests honestly, in-sample versus out-of-sample.

Every variant is scored on the training window (in-sample, IS) and on a later
window it was never tuned on (out-of-sample, OOS). A change is only worth
adopting if it helps on IS *and* does not hurt on OOS. A 95% bootstrap interval
on the mean trade shows whether a result is distinguishable from zero at all.

    python -m research.evaluate baseline no_chase ...   writes reports/phase4_<...>.txt
"""

import csv
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402

IS_END = "2026-01-31"           # training window: 2024-10 .. 2026-01
RISK_BUDGET = 2000.0            # 1% of the 2,00,000 paper capital
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def load(label):
    path = HISTORY_DIR / "backtests" / f"{label}.csv"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row["net"] = float(row["net"])
        row["R"] = row["net"] / RISK_BUDGET
    return rows


def bootstrap(values, rounds=4000, seed=7):
    if len(values) < 5:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(values, k=len(values))) for _ in range(rounds))
    return means[int(0.025 * rounds)], means[int(0.975 * rounds)]


# Pre-registered 2026-10-09 (docs/STRATEGY_LAB.md section 1, rule 8) for round 4+.
BLOCK_REPS = 10_000
BLOCK_SEED = 20261009
MIN_WEEKS = 30


def week_of(day: str) -> tuple[int, int]:
    """ISO calendar (year, week) of a position's ENTRY date."""
    from datetime import date
    year, week, _ = date.fromisoformat(day).isocalendar()
    return year, week


def block_bootstrap(trades, value="R", day="day"):
    """Weekly block bootstrap of the mean per-trade value.

    Resamples whole calendar weeks (of entry dates) with replacement, so trades
    that share a week's market regime move together. Returns
    (mean, low, high, weeks, trades, status); status is INCONCLUSIVE when fewer
    than MIN_WEEKS independent weeks exist. Does not address dependence beyond a
    week or selection across many strategies; see the lab file.
    """
    blocks = defaultdict(list)
    for trade in trades:
        blocks[week_of(trade[day])].append(float(trade[value]))
    weeks = list(blocks.values())
    values = [v for block in weeks for v in block]
    if not values:
        return float("nan"), float("nan"), float("nan"), 0, 0, "NO_TRADES"
    mean = statistics.fmean(values)
    if len(weeks) < MIN_WEEKS:
        return mean, float("nan"), float("nan"), len(weeks), len(values), "INCONCLUSIVE"
    rng = random.Random(BLOCK_SEED)
    means = []
    for _ in range(BLOCK_REPS):
        sample = [v for block in rng.choices(weeks, k=len(weeks)) for v in block]
        means.append(statistics.fmean(sample))
    means.sort()
    return (mean, means[int(0.025 * BLOCK_REPS)], means[int(0.975 * BLOCK_REPS) - 1],
            len(weeks), len(values), "OK")


def summary(rows):
    if not rows:
        return dict(n=0)
    r = [row["R"] for row in rows]
    wins = [x for x in r if x > 0]
    losses = [x for x in r if x < 0]
    daily = defaultdict(float)
    for row in rows:
        daily[row["day"]] += row["net"]
    peak = running = worst = 0.0
    for day in sorted(daily):
        running += daily[day]
        peak = max(peak, running)
        worst = min(worst, running - peak)
    low, high = bootstrap(r)
    return dict(n=len(r), win=len(wins) / len(r) * 100, net=sum(row["net"] for row in rows),
                meanR=statistics.fmean(r), lo=low, hi=high,
                pf=(sum(wins) / -sum(losses)) if losses else float("inf"),
                avg_win=statistics.fmean(wins) if wins else 0.0,
                avg_loss=statistics.fmean(losses) if losses else 0.0, dd=worst,
                days=len(daily))


def line(name, s):
    if not s["n"]:
        return f"   {name:<26} no trades"
    return (f"   {name:<26} n={s['n']:>4}  win {s['win']:5.1f}%  net {s['net']:>10,.0f}  "
            f"mean {s['meanR']:+.3f}R [{s['lo']:+.3f},{s['hi']:+.3f}]  PF {s['pf']:.2f}  "
            f"maxDD {s['dd']:>9,.0f}")


def breakdown(rows, title, key):
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    say(f"  by {title}:")
    for name in sorted(groups):
        say(line(str(name), summary(groups[name])))


def slot(row):
    hour, minute = map(int, row["opened"].split(":"))
    if hour * 60 + minute < 10 * 60 + 15:
        return "1 open-10:15"
    if hour * 60 + minute < 11 * 60 + 30:
        return "2 10:15-11:30"
    if hour * 60 + minute < 13 * 60 + 30:
        return "3 11:30-13:30"
    return "4 13:30-close"


def rank_bucket(row):
    try:
        value = float(row["vix_rank"])
    except (TypeError, ValueError):
        return "unknown"
    return "<30" if value < 30 else "30-70" if value < 70 else "70-90" if value < 90 else ">=90"


def gap_bucket(row):
    try:
        value = float(row["gap_pct"])
    except (TypeError, ValueError):
        return "unknown"
    if abs(value) < 0.2:
        return "flat"
    side = "up" if value > 0 else "down"
    return f"{side} {'>=0.6' if abs(value) >= 0.6 else '0.2-0.6'}%"


def main(labels) -> int:
    say("PHASE 3/4 - STRATEGY BACKTEST ON REAL EXPIRED-OPTION PRICES")
    say(f"In-sample (IS): start .. {IS_END}   Out-of-sample (OOS): after {IS_END}")
    say("budgetR = net P&L / Rs 2,000 risk budget (not comparable with option_sim proxyR).")
    say("[a,b] = 95% bootstrap interval of mean budgetR;")
    say("an interval that includes 0 means the result is not distinguishable from luck.")
    say("Assumptions: modelled 0.5% bid/ask, computed IV/greeks, 5-minute stop checks,")
    say("no AI review, charges included.")
    say("=" * 110)
    loaded = {label: load(label) for label in labels}
    verdicts = {}
    for label, rows in loaded.items():
        if rows is None:
            say(f"{label}: not run")
            continue
        ins = [row for row in rows if row["day"] <= IS_END]
        say(f"{label}")
        result = summary(ins)
        say(line("in-sample", result))
        verdicts[label] = bool(result["n"] >= 80 and result.get("meanR", 0) > 0
                               and result.get("lo", -1) > -0.05)
        oos = load(label + "_oos")       # exists only after a gated --oos run
        if oos:
            say(line("out-of-sample", summary(oos)))
    base = loaded.get(labels[0])
    if base:
        # Breakdowns are for finding hypotheses, so they only ever look at the
        # training window. The out-of-sample window stays unseen until judged.
        base = [row for row in base if row["day"] <= IS_END]
        say("")
        say(f"BREAKDOWNS for {labels[0]} (in-sample only)")
        breakdown(base, "entry time", slot)
        breakdown(base, "direction", lambda r: r["direction"])
        breakdown(base, "exit reason", lambda r: r["exit_reason"])
        breakdown(base, "VIX rank", rank_bucket)
        breakdown(base, "opening gap", gap_bucket)
        breakdown(base, "days to expiry", lambda r: f"{int(r['dte'])}d" if r.get("dte") else "?")
        breakdown(base, "confidence", lambda r: r.get("confidence", "?"))
    import json
    from research.manifest import record_assessment
    for label, verdict in verdicts.items():
        # A verdict is only recorded against the fingerprint of the run that produced it.
        stats_path = HISTORY_DIR / "backtests" / f"{label}.stats.json"
        meta = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {}
        if meta.get("fingerprint"):
            record_assessment("engine_backtest", {label: verdict},
                              {label: meta["fingerprint"]}, meta.get("run_id", ""))
        else:
            say(f"{label}: no fingerprint on record; verdict NOT recorded (rerun the backtest)")
    say(f"IS verdicts (n>=80, mean>0, CI low>-0.05): {verdicts}")
    folder = HISTORY_DIR / "reports"
    folder.mkdir(exist_ok=True)
    (folder / f"phase4_{'_'.join(labels)[:80]}.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["baseline"]))
