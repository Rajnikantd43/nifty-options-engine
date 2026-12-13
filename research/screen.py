"""Index-level screen of the pre-registered strategies in docs/STRATEGY_LAB.md.

Implements section 4 of the lab file literally. In-sample first; a strategy's
out-of-sample result is computed only if it passes the in-sample selection rule,
so the OOS window cannot steer which strategies look good.

    python -m research.screen            report -> reports/screen_round1.txt
"""

import argparse
import csv
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402
from research.evaluate import bootstrap  # noqa: E402
from research.manifest import (  # noqa: E402
    fingerprint, oos_allowed, record_assessment, write_manifest,
)

STAGE = "screen_round1"
RULE = "IS n>=80, mean net>0, iid bootstrap R CI low>-0.05 (round-1 rule as registered)"
# Option-stage training window. Round 2 needs index trades on these dates; they
# overlap the index OOS window (2025-01 .. 2026-01), which round 2 therefore
# consumed. Recorded in docs/STRATEGY_LAB.md; from round 4 one split applies.
OPTION_IS_END = "2026-01-31"

IS_END = "2024-12-31"
FRICTION_POINTS = 4.0
DECAY_POINTS_PER_HOUR = 5.0
EXIT_BAR = "15:10"
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


@dataclass
class Day:
    date: str
    bars: list            # (ts, o, h, l, c)
    atr: list             # ATR at each bar (continuous series)
    vwap: list            # running typical-price mean
    prev_close: float
    expected: float       # E, points
    cheap: bool | None    # filter F

    def t(self, i):
        return self.bars[i][0][11:16]

    def index_of(self, clock):
        return next((i for i, bar in enumerate(self.bars) if bar[0][11:16] == clock), None)


def build_days():
    nifty = load_index("NIFTY")
    vix = load_index("VIX")
    days = sorted(d for d, bars in nifty.items() if len(bars) >= 70)
    vix_close = {d: bars[-1][4] for d, bars in vix.items() if bars}
    vix_days = sorted(vix_close)
    atr, previous_close = None, None
    result = []
    closes = []
    for position, day in enumerate(days):
        bars = sorted(nifty[day])
        atrs, vwaps, total = [], [], 0.0
        for count, (_, o, h, l, c) in enumerate(bars, 1):
            tr = h - l if previous_close is None else max(h - l, abs(h - previous_close), abs(l - previous_close))
            atr = tr if atr is None else (atr * 13 + tr) / 14
            atrs.append(atr)
            total += (h + l + c) / 3
            vwaps.append(total / count)
            previous_close = c
        if position:
            prior = days[position - 1]
            prev_close = nifty[prior][-1][4]
            prev_vix = next((vix_close[d] for d in reversed(vix_days) if d < day), None)
            if prev_vix:
                cheap = None
                if len(closes) >= 6:
                    rets = [math.log(b / a) for a, b in zip(closes[-6:], closes[-5:])]
                    realised = statistics.pstdev(rets) * math.sqrt(252) * 100
                    cheap = realised >= prev_vix
                result.append(Day(day, bars, atrs, vwaps, prev_close,
                                  prev_close * prev_vix / 100 / math.sqrt(252), cheap))
        closes.append(bars[-1][4])
    return result


SKIPS: dict[str, int] = defaultdict(int)


def _minutes(a: str, b: str) -> float:
    """Elapsed minutes between two bar-start timestamps (not a row count)."""
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60


def simulate(day, entry_i, direction, entry, stop, target=None, exit_clock=EXIT_BAR):
    """Walk bars after entry_i. Returns a trade dict or None."""
    risk = (entry - stop) * direction
    if risk <= 0:
        return None
    if day.index_of(exit_clock) is None:
        # The specified hard-exit bar is missing: never substitute another bar.
        SKIPS["missing hard-exit bar"] += 1
        return None
    exit_price, exit_i, how = None, None, "TIME"
    for i in range(entry_i + 1, len(day.bars)):
        _, o, h, l, c = day.bars[i]
        if direction > 0:
            if l <= stop:
                exit_price, how = min(o, stop), "STOP"
            elif target is not None and h >= target:
                exit_price, how = target, "TARGET"
        else:
            if h >= stop:
                exit_price, how = max(o, stop), "STOP"
            elif target is not None and l <= target:
                exit_price, how = target, "TARGET"
        if exit_price is None and day.t(i) >= exit_clock:
            exit_price = c
        if exit_price is not None:
            exit_i = i
            break
    if exit_price is None:
        SKIPS["no exit reached"] += 1
        return None
    hours = _minutes(day.bars[entry_i][0], day.bars[exit_i][0]) / 60
    gross = (exit_price - entry) * direction
    net = gross - FRICTION_POINTS - DECAY_POINTS_PER_HOUR * hours
    return dict(day=day.date, time=day.t(entry_i), exit_time=day.t(exit_i),
                direction="LONG" if direction > 0 else "SHORT",
                entry=round(entry, 2), stop=round(stop, 2), exit=round(exit_price, 2), how=how,
                hours=round(hours, 2), gross=round(gross, 2), net=round(net, 2),
                R=round(net / risk, 4), risk=round(risk, 2), cheap=day.cheap)


def window(day, start, end):
    """Bar indices whose start clock is in [start, end]."""
    return [i for i in range(len(day.bars)) if start <= day.t(i) <= end]


# ---------------------------------------------------------------- strategies

def s1(day, *, stop_cap_fraction=0.5, target_multiple=2.0):
    """S1 opening-range breakout; optional keyword parameters are for bounded sensitivity only.

    Defaults preserve the preregistered S1 rule exactly. Any non-default values
    are diagnostic neighbors, never a replacement rule or promotion candidate.
    """
    rng = window(day, "09:15", "09:40")
    if len(rng) < 6:
        return None
    high = max(day.bars[i][2] for i in rng)
    low = min(day.bars[i][3] for i in rng)
    for i in window(day, "09:45", "12:55"):
        c = day.bars[i][4]
        if c > high or c < low:
            direction = 1 if c > high else -1
            stop = low if direction > 0 else high
            if (c - stop) * direction > stop_cap_fraction * day.expected:
                stop = c - direction * stop_cap_fraction * day.expected
            return simulate(day, i, direction, c, stop,
                            c + direction * target_multiple * (c - stop) * direction)
    return None


def _gap(day):
    return day.bars[0][1] / day.prev_close - 1


def s2(day):
    gap = _gap(day)
    i = day.index_of("09:25")
    if abs(gap) < 0.006 or i is None:
        return None
    c, opening, atr = day.bars[i][4], day.bars[0][1], day.atr[i]
    lows = min(b[3] for b in day.bars[:i + 1])
    highs = max(b[2] for b in day.bars[:i + 1])
    if gap > 0 and c >= opening:
        stop = min(lows, c - 0.25 * atr)
        return simulate(day, i, 1, c, stop, c + 2 * (c - stop))
    if gap < 0 and c <= opening:
        stop = max(highs, c + 0.25 * atr)
        return simulate(day, i, -1, c, stop, c - 2 * (stop - c))
    return None


def s3(day):
    gap = _gap(day)
    i = day.index_of("09:25")
    if not 0.002 <= abs(gap) < 0.006 or i is None:
        return None
    c, opening, atr = day.bars[i][4], day.bars[0][1], day.atr[i]
    if gap > 0 and c < opening:
        stop = max(b[2] for b in day.bars[:i + 1]) + 0.25 * atr
        direction = -1
    elif gap < 0 and c > opening:
        stop = min(b[3] for b in day.bars[:i + 1]) - 0.25 * atr
        direction = 1
    else:
        return None
    target = day.prev_close
    if (target - c) * direction < 0.5 * abs(c - stop):
        return None
    return simulate(day, i, direction, c, stop, target)


def s4(day):
    trend = window(day, "09:30", "10:55")
    if not trend:
        return None
    last = trend[-1]
    opening = day.bars[0][1]
    if all(day.bars[i][4] > day.vwap[i] for i in trend) and day.bars[last][4] > opening:
        direction = 1
    elif all(day.bars[i][4] < day.vwap[i] for i in trend) and day.bars[last][4] < opening:
        direction = -1
    else:
        return None
    for i in window(day, "11:00", "13:55"):
        _, o, h, l, c = day.bars[i]
        v = day.vwap[i]
        if direction > 0 and l <= v < c:
            stop = l - 0.25 * day.atr[i]
            return simulate(day, i, 1, c, stop, c + 2 * (c - stop))
        if direction < 0 and h >= v > c:
            stop = h + 0.25 * day.atr[i]
            return simulate(day, i, -1, c, stop, c - 2 * (stop - c))
    return None


def s5(day):
    i = day.index_of("14:25")
    if i is None:
        return None
    move = day.bars[i][4] - day.bars[0][1]
    if abs(move) < 0.5 * day.expected:
        return None
    direction = 1 if move > 0 else -1
    c = day.bars[i][4]
    return simulate(day, i, direction, c, c - direction * 1.5 * day.atr[i])


def s6(day):
    morning = window(day, "09:15", "12:25")
    if not morning:
        return None
    high = max(day.bars[i][2] for i in morning)
    low = min(day.bars[i][3] for i in morning)
    if high - low >= 0.6 * day.expected:
        return None
    mid = (high + low) / 2
    for i in window(day, "12:30", "14:25"):
        c = day.bars[i][4]
        if c > high or c < low:
            direction = 1 if c > high else -1
            return simulate(day, i, direction, c, mid, c + direction * 2 * abs(c - mid))
    return None


def s7(day):
    crosses, side = 0, None
    for i in range(len(day.bars)):
        c, v = day.bars[i][4], day.vwap[i]
        now = c > v
        if side is not None and now != side:
            crosses += 1
        side = now
        clock = day.t(i)
        if clock < "10:30" or clock > "13:55" or crosses < 3:
            continue
        distance = c - v
        if abs(distance) >= 1.5 * day.atr[i]:
            direction = -1 if distance > 0 else 1
            return simulate(day, i, direction, c, c - direction * day.atr[i], v)
    return None


STRATEGIES = {"S1": s1, "S2": s2, "S3": s3, "S4": s4, "S5": s5, "S6": s6, "S7": s7}


def stats(trades):
    if not trades:
        return "n=0"
    r = [t["R"] for t in trades]
    net = [t["net"] for t in trades]
    lo, hi = bootstrap(r)
    wins = sum(x > 0 for x in net)
    return (f"n={len(r):>4}  win {wins / len(r) * 100:5.1f}%  mean net {statistics.fmean(net):+6.1f} pts  "
            f"mean R {statistics.fmean(r):+.3f} [{lo:+.3f},{hi:+.3f}]  "
            f"total {sum(net):+8.0f} pts"), statistics.fmean(net), lo, len(r)


def _write(path, trades):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        if trades:
            writer = csv.DictWriter(handle, fieldnames=list(trades[0]))
            writer.writeheader()
            writer.writerows(trades)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--oos", metavar="ID",
                        help="simulate the OOS window for ONE strategy whose IS PASS is on record")
    parser.add_argument("--option-window", action="store_true",
                        help=f"write trades through {OPTION_IS_END} as round-2 inputs (no assessment)")
    args = parser.parse_args(argv)
    every = build_days()
    folder = HISTORY_DIR / "screens"
    folder.mkdir(exist_ok=True)
    constants = {"friction_points": FRICTION_POINTS, "decay_points_per_hour": DECAY_POINTS_PER_HOUR,
                 "exit_bar": EXIT_BAR, "min_bars": 70}
    prints = {name: fingerprint(STAGE, name, window=[every[0].date, IS_END], rule=RULE,
                                extra=constants) for name in STRATEGIES}
    run_id = write_manifest(f"{STAGE}{'_oos_' + args.oos if args.oos else ''}"
                            f"{'_optionwindow' if args.option_window else ''}",
                            extra={"is_end": IS_END, **constants}, fingerprints=prints)

    if args.oos:
        # The gate: nothing after IS_END is simulated unless THIS exact
        # configuration (code, data, settings, rule) passed IS on record.
        if not oos_allowed(STAGE, args.oos, prints[args.oos]):
            print(f"Refused: {args.oos} has no IS PASS recorded for this exact fingerprint.")
            return 2
        days = [d for d in every if d.date > IS_END]
        trades = [t for t in (STRATEGIES[args.oos](d) for d in days) if t]
        _write(folder / f"{args.oos}_oos.csv", trades)
        result = stats(trades)
        say(f"{args.oos}  OOS {result if isinstance(result, str) else result[0]}")
        return 0

    end = OPTION_IS_END if args.option_window else IS_END
    days = [d for d in every if d.date <= end]
    if args.option_window:
        for name, rule in STRATEGIES.items():
            _write(folder / f"{name}_optwindow.csv", [t for t in (rule(d) for d in days) if t])
        print(f"Wrote round-2 inputs through {end}; no assessment recorded.")
        return 0

    say(f"SCREEN ROUND 1 (docs/STRATEGY_LAB.md section 4)  {days[0].date} .. {days[-1].date}")
    say(f"IS only (.. {IS_END}). Costs: {FRICTION_POINTS} pts + {DECAY_POINTS_PER_HOUR} pts/hour held.")
    say("Selection: n>=80, mean net>0, R CI lower bound > -0.05. OOS is a separate, gated run.")
    say("=" * 110)
    results = {}
    for name, rule in STRATEGIES.items():
        ins = [t for t in (rule(day) for day in days) if t]
        _write(folder / f"{name}.csv", ins)
        result = stats(ins)
        if isinstance(result, str):
            say(f"{name}  IS  {result}")
            results[name] = False
            continue
        text, mean_net, lo, n = result
        ok = n >= 80 and mean_net > 0 and lo > -0.05
        results[name] = ok
        say(f"{name}  IS  {text}  -> {'PASS' if ok else 'fail'}")
        cheap = [t for t in ins if t["cheap"]]
        dear = [t for t in ins if t["cheap"] is False]
        for label, group in (("    F cheap", cheap), ("    F dear ", dear)):
            r = stats(group)
            say(f"{label}  {r if isinstance(r, str) else r[0]}")
        exits = defaultdict(int)
        for t in ins:
            exits[t["how"]] += 1
        say(f"    exits: {dict(exits)}  median hold {statistics.median(t['hours'] for t in ins):.2f} h")
    record_assessment(STAGE, results, prints, run_id, {"skips": dict(SKIPS)})
    say()
    say(f"Passed IS: {[k for k, ok in results.items() if ok] or 'none'}   skips: {dict(SKIPS)}")
    reports = HISTORY_DIR / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "screen_round1.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
