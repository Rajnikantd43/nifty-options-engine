"""Phase 2: what NIFTY and India VIX history say, before any strategy is run.

Index-level statistics on the downloaded 5-minute history. Each section tests
a specific belief the strategy relies on, and reports sample sizes so a
pattern built on a handful of days is visible as such.

    python -m research.patterns            writes reports/phase2_patterns.txt

No option prices are used here; Phase 3 uses the real expired-option candles.
"""

import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402

SQRT252 = math.sqrt(252)
OUT: list[str] = []


def say(text: str = "") -> None:
    OUT.append(text)
    print(text)


def pct(part: int, whole: int) -> str:
    return f"{part / whole * 100:5.1f}% (n={whole})" if whole else "  n/a (n=0)"


def mean(values):
    return statistics.fmean(values) if values else float("nan")


def median(values):
    return statistics.median(values) if values else float("nan")


def atr_series(bars, period=14):
    """Wilder ATR over a continuous 5-minute series, value at each bar."""
    out, atr, previous = [], None, None
    for _, _, high, low, close in bars:
        true_range = high - low if previous is None else max(
            high - low, abs(high - previous), abs(low - previous))
        atr = true_range if atr is None else (atr * (period - 1) + true_range) / period
        out.append(atr)
        previous = close
    return out


def load():
    nifty = {d: bars for d, bars in load_index("NIFTY").items() if len(bars) >= 60}
    vix = load_index("VIX")
    days = sorted(nifty)
    vix_close = {d: bars[-1][4] for d, bars in vix.items() if bars}
    return nifty, vix_close, days


def section_a_variance_premium(nifty, vix_close, days):
    say("A. ARE OPTIONS FAIRLY PRICED? implied (previous day's VIX) vs realised move")
    say("   Implied 1-sigma day = prev close x prev VIX / sqrt(252).")
    ratios_cc, ratios_range, beyond = [], [], 0
    by_rank = defaultdict(list)
    history: list[float] = []
    usable = 0
    for previous, today in zip(days, days[1:]):
        if previous not in vix_close:
            continue
        prev_close = nifty[previous][-1][4]
        implied = prev_close * vix_close[previous] / 100 / SQRT252
        bars = nifty[today]
        close_move = abs(bars[-1][4] - prev_close)
        day_range = max(b[2] for b in bars) - min(b[3] for b in bars)
        ratios_cc.append(close_move / implied)
        ratios_range.append(day_range / implied)
        beyond += close_move > implied
        usable += 1
        if len(history) >= 120:
            rank = sum(v < vix_close[previous] for v in history[-252:]) / len(history[-252:]) * 100
            bucket = "rank<30" if rank < 30 else "30-70" if rank < 70 else "70-90" if rank < 90 else "rank>=90"
            by_rank[bucket].append(close_move / implied)
        history.append(vix_close[previous])
    say(f"   Days: {usable}")
    say(f"   Close-to-close move / implied: median {median(ratios_cc):.2f}, mean {mean(ratios_cc):.2f}"
        "   (fair pricing: median ~0.67, mean ~0.80)")
    say(f"   Days moving more than implied 1-sigma: {pct(beyond, usable)}   (fair: ~32%)")
    say(f"   Intraday high-low range / implied: median {median(ratios_range):.2f}")
    say("   By VIX rank (prior 252 days) -> median realised/implied close move:")
    for bucket in ("rank<30", "30-70", "70-90", "rank>=90"):
        values = by_rank.get(bucket, [])
        say(f"     {bucket:<9} median {median(values):.2f}  mean {mean(values):.2f}  n={len(values)}")
    say()


def section_b_time_of_day(nifty, days):
    say("B. TIME OF DAY: average absolute move per 30-minute slot (points), and trend persistence")
    slots = defaultdict(list)
    same, total = 0, 0
    for day in days:
        bars = nifty[day]
        by_time = {b[0][11:16]: b for b in bars}
        for start in ("09:15", "09:45", "10:15", "10:45", "11:15", "11:45", "12:15",
                      "12:45", "13:15", "13:45", "14:15", "14:45"):
            h, m = map(int, start.split(":"))
            end_minutes = h * 60 + m + 25
            end = f"{end_minutes // 60:02d}:{end_minutes % 60:02d}"
            if start in by_time and end in by_time:
                slots[start].append(abs(by_time[end][4] - by_time[start][1]))
        if "09:40" in by_time:
            first = by_time["09:40"][4] - bars[0][1]
            rest = bars[-1][4] - by_time["09:40"][4]
            if abs(first) > 0 and abs(rest) > 0:
                total += 1
                same += (first > 0) == (rest > 0)
    for start, values in slots.items():
        say(f"   {start}  avg |move| {mean(values):6.1f}  n={len(values)}")
    say(f"   First 30 minutes' direction continues to the close: {pct(same, total)}   (coin flip: 50%)")
    say()


def section_c_gaps(nifty, days):
    say("C. OPENING GAPS (open vs previous close): fill = touches previous close")
    buckets = defaultdict(lambda: [0, 0, 0, 0])   # n, filled by 10:15, filled by close, extended
    for previous, today in zip(days, days[1:]):
        prev_close = nifty[previous][-1][4]
        bars = nifty[today]
        opening = bars[0][1]
        gap = (opening / prev_close - 1) * 100
        if abs(gap) < 0.2:
            label = "flat (<0.2%)"
        elif gap > 0:
            label = "up 0.2-0.6%" if gap < 0.6 else "up >=0.6%"
        else:
            label = "down 0.2-0.6%" if gap > -0.6 else "down >=0.6%"
        stats = buckets[label]
        stats[0] += 1
        if label.startswith("flat"):
            continue
        up = gap > 0
        early = [b for b in bars if b[0][11:16] <= "10:10"]
        touched = (lambda bs: any(b[3] <= prev_close for b in bs)) if up else \
                  (lambda bs: any(b[2] >= prev_close for b in bs))
        stats[1] += touched(early)
        stats[2] += touched(bars)
        stats[3] += (bars[-1][4] > opening) if up else (bars[-1][4] < opening)
    for label in ("down >=0.6%", "down 0.2-0.6%", "flat (<0.2%)", "up 0.2-0.6%", "up >=0.6%"):
        n, early, late, extended = buckets[label]
        if label.startswith("flat"):
            say(f"   {label:<15} n={n}")
            continue
        say(f"   {label:<15} filled by 10:15 {pct(early, n)} | by close {pct(late, n)} | "
            f"closed beyond the open in gap direction {pct(extended, n)}")
    say()


def section_d_chase(nifty, vix_close, days):
    say("D. ANTI-CHASE: forward move in the day's direction after the day exceeded its")
    say("   implied 1-sigma move (from the day's low for up days / high for down days).")
    groups = defaultdict(lambda: defaultdict(list))
    for previous, today in zip(days, days[1:]):
        if previous not in vix_close:
            continue
        bars = nifty[today]
        atrs = atr_series(nifty[previous][-40:] + bars)[40 if len(nifty[previous]) >= 40 else len(nifty[previous]):]
        implied = nifty[previous][-1][4] * vix_close[previous] / 100 / SQRT252
        low = high = None
        for i, bar in enumerate(bars):
            low = bar[3] if low is None else min(low, bar[3])
            high = bar[2] if high is None else max(high, bar[2])
            clock = bar[0][11:16]
            if not "09:45" <= clock <= "14:30" or i + 12 >= len(bars):
                continue
            close, atr = bar[4], atrs[i]
            for direction in ("up", "down"):
                travelled = close - low if direction == "up" else high - close
                pullback = high - close if direction == "up" else close - low
                used = travelled / implied
                if used <= 1.0:
                    label = "not extended (<=1.0x)"
                elif pullback < 0.5 * atr:
                    label = "extended, AT the extreme"
                else:
                    label = "extended, after >=0.5 ATR pullback"
                # Only score continuation setups: price is moving that way.
                if (direction == "up") != (close > bars[max(i - 3, 0)][4]):
                    continue
                sign = 1 if direction == "up" else -1
                for horizon in (6, 12):
                    groups[label][horizon].append(sign * (bars[i + horizon][4] - close) / atr)
    for label in ("not extended (<=1.0x)", "extended, AT the extreme", "extended, after >=0.5 ATR pullback"):
        line = f"   {label:<36}"
        for horizon in (6, 12):
            values = groups[label][horizon]
            wins = sum(v > 0 for v in values)
            line += (f" | +{horizon * 5}m: mean {mean(values):+.3f} ATR, "
                     f"in favour {wins / len(values) * 100:4.1f}%" if values else f" | +{horizon * 5}m: n/a")
        say(line + f"  (bars={len(groups[label][6])})")
    say("   Bars overlap heavily (consecutive bars of the same move); treat n as an upper bound.")
    say()


def section_e_expiry(nifty, days):
    say("E. EXPIRY DAY vs OTHER DAYS (expiries from the broker's expired list, Oct 2024+)")
    path = HISTORY_DIR / "options" / "expiries.json"
    if not path.exists():
        say("   expiries.json not downloaded yet")
        say()
        return
    expiries = set(json.loads(path.read_text(encoding="utf-8")))
    first = min(expiries)
    stats = {True: defaultdict(list), False: defaultdict(list)}
    for day in days:
        if day < first:
            continue
        bars = nifty[day]
        is_expiry = day in expiries
        by_time = {b[0][11:16]: b for b in bars}
        stats[is_expiry]["range"].append(max(b[2] for b in bars) - min(b[3] for b in bars))
        if "13:00" in by_time:
            stats[is_expiry]["after13"].append(abs(bars[-1][4] - by_time["13:00"][4]))
    for flag, label in ((True, "expiry days"), (False, "other days")):
        s = stats[flag]
        say(f"   {label:<12} median range {median(s['range']):6.1f} | median |13:00->close| "
            f"{median(s['after13']):5.1f}  (n={len(s['range'])})")
    say()


def main() -> int:
    nifty, vix_close, days = load()
    if len(days) < 100:
        print("Not enough NIFTY history downloaded yet.")
        return 1
    say(f"PHASE 2 - NIFTY PATTERN STUDY  ({days[0]} .. {days[-1]}, {len(days)} sessions)")
    say("=" * 78)
    section_a_variance_premium(nifty, vix_close, days)
    section_b_time_of_day(nifty, days)
    section_c_gaps(nifty, days)
    section_d_chase(nifty, vix_close, days)
    section_e_expiry(nifty, days)
    folder = HISTORY_DIR / "reports"
    folder.mkdir(exist_ok=True)
    (folder / "phase2_patterns.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
