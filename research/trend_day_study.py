"""Trend-day playbook T1-T3, pre-registered in docs/STRATEGY_LAB.md (2026-10-16 07:30 IST).

The detector is the live alert rule TD-v0 (`app.reports.early_alerts.trend_day`),
evaluated at each closed 5m bar from 10:10 to 14:25; the first firing bar is the
day's event. T1 scores the index continuation, T2/T3 price a pullback entry on
real expired ATM options. In-sample first; OOS only for a recorded IS PASS.

    python -m research.trend_day_study            IS report -> reports/trend_day_is.txt
    python -m research.trend_day_study --oos      OOS for tests that passed IS
"""

import csv
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.reports.early_alerts import trend_day  # noqa: E402
from research.download_history import HISTORY_DIR  # noqa: E402
from research.evaluate import week_of  # noqa: E402
from research.manifest import (  # noqa: E402
    fingerprint, oos_allowed, record_assessment, write_manifest,
)
from research.option_sim import STALE, price_trade  # noqa: E402

STAGE = "trend_day_t1_t3"
IS_START, IS_END, OOS_END = "2024-10-01", "2026-01-31", "2026-10-06"
TESTS = 3
ALPHA = 0.05 / TESTS                    # Bonferroni, two-sided
BLOCK_REPS, BLOCK_SEED, MIN_WEEKS = 10_000, 20261016, 30
FIRE_FROM, FIRE_UNTIL = "10:10", "14:25"
PULLBACK_UNTIL, ENTRY_UNTIL, EXIT_BAR = "13:55", "14:00", "15:10"
EMA_LEN, NEAR_ATR, STOP_PAD_ATR, STOP_CAP_E, TRAIL_BARS = 20, 0.25, 0.1, 0.5, 3
RULES = {"T1": "IS days>=40, mean C>0, Bonferroni weekly-block low>0",
         "T2": "IS n>=40, weeks>=30, mean proxyR>0, Bonferroni weekly-block low>-0.05",
         "T3": "IS n>=40, weeks>=30, mean proxyR>0, Bonferroni weekly-block low>-0.05"}
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def block_ci(rows, value, alpha=ALPHA):
    """Weekly block bootstrap of the mean; (mean, low, high, weeks, status)."""
    blocks = defaultdict(list)
    for row in rows:
        blocks[week_of(row["day"])].append(float(row[value]))
    weeks = list(blocks.values())
    values = [v for b in weeks for v in b]
    if not values:
        return float("nan"), float("nan"), float("nan"), 0, "NO_DATA"
    mean = statistics.fmean(values)
    if len(weeks) < MIN_WEEKS:
        return mean, float("nan"), float("nan"), len(weeks), "INCONCLUSIVE"
    rng = random.Random(BLOCK_SEED)
    means = sorted(statistics.fmean([v for b in rng.choices(weeks, k=len(weeks)) for v in b])
                   for _ in range(BLOCK_REPS))
    lo = means[int(alpha / 2 * BLOCK_REPS)]
    hi = means[int((1 - alpha / 2) * BLOCK_REPS) - 1]
    return mean, lo, hi, len(weeks), "OK"


def _rows(bars):
    return [{"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "closed": "true"}
            for ts, o, h, l, c in bars]


def emas(days):
    """5m EMA20 of closes, continuous across sessions (warm-up from earlier days)."""
    k, value, out = 2 / (EMA_LEN + 1), None, {}
    for day in days:
        series = []
        for bar in day.bars:
            value = bar[4] if value is None else value + k * (bar[4] - value)
            series.append(value)
        out[day.date] = series
    return out


def detect(day):
    """First TD-v0 firing bar between 10:10 and 14:25: (index, direction) or None."""
    rows = _rows(day.bars)
    for i in range(len(rows)):
        if not FIRE_FROM <= day.t(i) <= FIRE_UNTIL:
            continue
        side, _ = trend_day(rows[: i + 1])
        if side:
            return i, (1 if side == "UP" else -1)
    return None


def pullback_entry(day, fire_i, d, ema):
    """T2/T3 shared entry: pullback to EMA20 then a close beyond the pullback bar."""
    for j in range(fire_i + 1, len(day.bars)):
        if day.t(j) > PULLBACK_UNTIL:
            return None
        _, _, h, l, c = day.bars[j]
        near = (l - ema[j] <= NEAR_ATR * day.atr[j]) if d > 0 else (ema[j] - h <= NEAR_ATR * day.atr[j])
        if near and (c - ema[j]) * d > 0:
            trigger = h if d > 0 else l
            for k in range(j + 1, len(day.bars)):
                if day.t(k) > ENTRY_UNTIL:
                    return None
                ck = day.bars[k][4]
                if (ck - trigger) * d > 0:
                    stop = (l - STOP_PAD_ATR * day.atr[j]) if d > 0 else (h + STOP_PAD_ATR * day.atr[j])
                    if (ck - stop) * d > STOP_CAP_E * day.expected:
                        stop = ck - d * STOP_CAP_E * day.expected
                    return k, ck, stop
            return None
    return None


def walk(day, k, d, entry, stop, trail):
    """Exit bar index and how. Stop checked on each later bar; trail tightens after closes."""
    if day.index_of(EXIT_BAR) is None:
        return None
    for i in range(k + 1, len(day.bars)):
        _, o, h, l, c = day.bars[i]
        if (l <= stop) if d > 0 else (h >= stop):
            return i, "STOP"
        if day.t(i) >= EXIT_BAR:
            return i, "TIME"
        if trail:
            recent = day.bars[max(k + 1, i - TRAIL_BARS + 1): i + 1]
            level = min(b[3] for b in recent) if d > 0 else max(b[2] for b in recent)
            stop = max(stop, level) if d > 0 else min(stop, level)
    return None


def events(days, ema):
    out = []
    for day in days:
        hit = detect(day)
        if hit is None:
            out.append(dict(day=day.date, fired=False))
            continue
        i, d = hit
        p = day.bars[i][4]
        x = day.index_of(EXIT_BAR)
        later = day.bars[i + 1: (x + 1) if x is not None else None]
        ev = dict(day=day.date, fired=True, d=d, time=day.t(i), price=p,
                  C=(d * (day.bars[x][4] - p)) if x is not None else None,
                  mfe=max((d * ((b[2] if d > 0 else b[3]) - p) for b in later), default=0.0),
                  mae=min((d * ((b[3] if d > 0 else b[2]) - p) for b in later), default=0.0))
        entry = pullback_entry(day, i, d, ema[day.date])
        if entry:
            k, ck, stop = entry
            for name, trail in (("T2", True), ("T3", False)):
                ex = walk(day, k, d, ck, stop, trail)
                if ex:
                    ev[name] = dict(day=day.date, direction="LONG" if d > 0 else "SHORT", entry=ck,
                                    time=day.t(k), exit_time=day.t(ex[0]), risk=abs(ck - stop), how=ex[1])
        out.append(ev)
    return out


def price(trades, settings):
    priced, skipped = [], 0
    for t in trades:
        result, _ = price_trade(t, "BUY", settings)
        if result is None:
            skipped += 1
        else:
            priced.append(dict(result, how=t["how"], time=t["time"], exit_time=t["exit_time"]))
    return priced, skipped


def report_t1(evs, label):
    fired = [e for e in evs if e["fired"] and e["C"] is not None]
    say(f"T1 {label}: sessions {len(evs)}, TD-v0 fired {len(fired)} ({len(fired) / max(len(evs), 1):.0%}); "
        f"UP {sum(e['d'] > 0 for e in fired)} / DOWN {sum(e['d'] < 0 for e in fired)}")
    if not fired:
        return None
    mean, lo, hi, weeks, status = block_ci(fired, "C")
    say(f"   continuation to 15:10: mean {mean:+.1f} pts [{lo:+.1f},{hi:+.1f}] ({weeks} weeks, {status}); "
        f"hit {sum(e['C'] > 0 for e in fired) / len(fired):.0%}; median {statistics.median(e['C'] for e in fired):+.1f}")
    say(f"   after firing: median best {statistics.median(e['mfe'] for e in fired):+.1f} pts, "
        f"median worst {statistics.median(e['mae'] for e in fired):+.1f} pts; "
        f"fire times {sorted(e['time'] for e in fired)[len(fired) // 2]} median")
    return len(fired), mean, lo


def report_trades(name, evs, settings, label):
    trades = [e[name] for e in evs if e.get(name)]
    priced, skipped = price(trades, settings)
    say(f"{name} {label}: entries {len(trades)}, priced {len(priced)} (unpriced {skipped})")
    if not priced:
        return None
    mean, lo, hi, weeks, status = block_ci(priced, "R")
    wins = sum(p["net"] > 0 for p in priced)
    hows = defaultdict(int)
    for p in priced:
        hows[p["how"]] += 1
    say(f"   win {wins / len(priced):.0%}  total Rs {sum(p['net'] for p in priced):+,.0f}  "
        f"mean net/trade Rs {statistics.fmean(p['net'] for p in priced):+,.0f}  exits {dict(hows)}")
    say(f"   mean proxyR {mean:+.3f} [{lo:+.3f},{hi:+.3f}] ({weeks} weeks, {status}, {1 - ALPHA:.1%} CI)")
    return len(priced), mean, lo, weeks


def engine_descriptive(evs):
    path = HISTORY_DIR / "backtests" / "baseline_20261013.csv"
    if not path.exists():
        say("Engine descriptive: baseline_20261013.csv missing")
        return
    fire = {e["day"]: e for e in evs if e["fired"]}
    with open(path, encoding="utf-8") as handle:
        trades = [t for t in csv.DictReader(handle) if IS_START <= t["day"] <= IS_END]
    groups = defaultdict(list)
    for t in trades:
        e = fire.get(t["day"])
        if e is None:
            groups["other days"].append(t)
        else:
            want = "CALL" if e["d"] > 0 else "PUT"
            when = "before" if t["opened"] < e["time"] else "after"
            side = "with" if t["direction"] == want else "against"
            groups[f"TD days, {side} trend, {when} firing"].append(t)
    say("Engine baseline trades (IS, descriptive only, no pass/fail):")
    for key in sorted(groups):
        rows = groups[key]
        nets = [float(t["net"]) for t in rows]
        say(f"   {key:<40} n={len(rows):>3}  mean net Rs {statistics.fmean(nets):+8,.0f}  "
            f"win {sum(n > 0 for n in nets) / len(nets):.0%}")
    traded = {t["day"] for t in trades if t["day"] in fire}
    say(f"   TD days with no engine trade: {len(fire) - len(traded)} of {len(fire)}")


def main(argv) -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    from research.screen import build_days
    settings = load_settings()
    oos = "--oos" in argv
    constants = dict(fire=[FIRE_FROM, FIRE_UNTIL], ema=EMA_LEN, near_atr=NEAR_ATR, pad=STOP_PAD_ATR,
                     cap=STOP_CAP_E, trail=TRAIL_BARS, exit=EXIT_BAR, alpha=ALPHA, reps=BLOCK_REPS)
    prints = {k: fingerprint(STAGE, k, settings, [IS_START, IS_END], RULES[k], constants) for k in RULES}
    run_id = write_manifest(f"{STAGE}{'_oos' if oos else ''}", settings,
                            {"is": [IS_START, IS_END], "oos_end": OOS_END, **constants}, prints)
    all_days = build_days()
    ema = emas(all_days)
    if oos:
        days = [d for d in all_days if IS_END < d.date <= OOS_END]
        evs = events(days, ema)
        say(f"OUT-OF-SAMPLE {IS_END} < day <= {OOS_END}")
        for key in RULES:
            if not oos_allowed(STAGE, key, prints[key]):
                say(f"{key}: refused (no IS PASS recorded for this exact fingerprint)")
                continue
            report_t1(evs, "OOS") if key == "T1" else report_trades(key, evs, settings, "OOS")
        (HISTORY_DIR / "reports" / "trend_day_oos.txt").write_text("\n".join(OUT), encoding="utf-8")
        return 0
    days = [d for d in all_days if IS_START <= d.date <= IS_END]
    evs = events(days, ema)
    say(f"TREND-DAY PLAYBOOK T1-T3 - in-sample {IS_START}..{IS_END} (pre-registered 2026-10-16)")
    say(f"Bonferroni k={TESTS}: block-bootstrap intervals are {1 - ALPHA:.1%} two-sided. Options: real ATM, 1 lot, "
        "half-spread + charges; stale prints rejected.")
    results = {}
    t1 = report_t1(evs, "IS")
    results["T1"] = bool(t1 and t1[0] >= 40 and t1[1] > 0 and t1[2] > 0)
    for key in ("T2", "T3"):
        r = report_trades(key, evs, settings, "IS")
        results[key] = bool(r and r[0] >= 40 and r[3] >= MIN_WEEKS and r[1] > 0 and r[2] > -0.05)
    engine_descriptive(evs)
    record_assessment(STAGE, results, prints, run_id, {"stale_prints_rejected": dict(STALE)})
    say(f"IS verdicts: {results}")
    (HISTORY_DIR / "reports" / "trend_day_is.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
