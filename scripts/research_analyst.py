"""NIFTY research analyst: one cycle from the app's 5m candle store. Research only.

Uses completed 5m bars only (a bar counts once its 5 minutes have ended by the
as-of time). Option chain, IV, ADX and volume are not in the store, so those
checks report UNAVAILABLE. This script never issues BUY CE or BUY PE.

    python scripts/research_analyst.py 2026-10-23 10:30 --historical
    python scripts/research_analyst.py 2026-10-23 --sweep   # every 5m cycle, HISTORICAL TEST
"""

import csv
import re
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BAR = timedelta(minutes=5)
PRIOR_DAYS = 10
DAY_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _read_day(day):
    path = ROOT / "data" / day / "candles_5m.csv"
    if not path.exists():
        return []
    bars = []
    with path.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["closed"] != "true":
                continue
            o, h, low, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            if o == h == low == c:  # flat placeholder bars, e.g. 15:15-15:20 on 23 Oct
                continue
            bars.append({"t": datetime.fromisoformat(row["timestamp"]), "o": o, "h": h, "l": low, "c": c})
    return bars


def _history(day):
    days = sorted(p.name for p in (ROOT / "data").iterdir() if p.is_dir() and DAY_DIR.match(p.name) and p.name < day)
    bars = []
    for d in days[-PRIOR_DAYS:]:
        bars += _read_day(d)
    return bars


def _resample(bars, minutes):
    """Complete buckets only, aligned to 09:15 IST inside each session."""
    size = minutes // 5
    groups = {}
    for b in bars:
        open_at = b["t"].replace(hour=9, minute=15, second=0, microsecond=0)
        key = (b["t"].date(), (b["t"] - open_at) // timedelta(minutes=minutes))
        groups.setdefault(key, []).append(b)
    out = []
    for key in sorted(groups):
        g = groups[key]
        if len(g) == size:
            out.append({"t": g[0]["t"], "o": g[0]["o"], "h": max(x["h"] for x in g),
                        "l": min(x["l"] for x in g), "c": g[-1]["c"]})
    return out


def _ema(values, length):
    alpha = 2 / (length + 1)
    level = values[0]
    for v in values[1:]:
        level = alpha * v + (1 - alpha) * level
    return level


def _trend(bars):
    """9/20 EMA stack on completed closes. Needs 20 bars."""
    if len(bars) < 20:
        return f"UNAVAILABLE ({len(bars)}/20 bars)"
    closes = [b["c"] for b in bars]
    e9, e20 = _ema(closes, 9), _ema(closes, 20)
    if closes[-1] > e9 > e20:
        return "BULLISH"
    if closes[-1] < e9 < e20:
        return "BEARISH"
    return "MIXED"


def _or_state(today, or_high, or_low):
    if or_high is None:
        return "NOT FORMED"
    after = today[3:]
    if not after:
        return "RANGE (no bars after 09:30)"
    closes = [b["c"] for b in after]
    last3 = closes[-3:]
    if closes[-1] > or_high:
        return "BREAKOUT UP (accepted)" if all(c > or_high for c in last3) else "ABOVE OR (not accepted)"
    if closes[-1] < or_low:
        return "BREAKDOWN (accepted)" if all(c < or_low for c in last3) else "BELOW OR (not accepted)"
    if any(c > or_high or c < or_low for c in closes):
        return "REJECTION (returned inside)"
    return "RANGE (inside OR)"


def _liquidity(today, or_high, or_low):
    if or_high is None or len(today) < 13:
        return "NONE (not enough bars)"
    recent, prior, last = today[-7:], today[-19:-7], today[-1]
    ref_low = min([or_low] + [b["l"] for b in prior])
    ref_high = max([or_high] + [b["h"] for b in prior])
    if any(b["l"] < ref_low for b in recent[:-1]) and last["c"] > ref_low:
        return "BULLISH (swept low, reclaimed)"
    if any(b["h"] > ref_high for b in recent[:-1]) and last["c"] < ref_high:
        return "BEARISH (swept high, rejected)"
    return "NONE"


def _pullback(today):
    if len(today) < 20:
        return f"UNAVAILABLE ({len(today)}/20 bars)"
    closes = [b["c"] for b in today]
    e9, e20 = _ema(closes, 9), _ema(closes, 20)
    last, recent = today[-1], today[-6:]
    if e9 > e20 and min(b["l"] for b in recent) <= e9 and last["c"] > e9:
        return "BULLISH"
    if e9 < e20 and max(b["h"] for b in recent) >= e9 and last["c"] < e9:
        return "BEARISH"
    return "NONE"


def _side(text):
    return text.split()[0] if text.startswith(("BULLISH", "BEARISH")) else None


def analyse(day, as_of, bars):
    """Completed bars only: nothing with a start time after as_of - 5 min is used."""
    done = [b for b in bars if b["t"] + BAR <= as_of]
    today = [b for b in done if b["t"].date().isoformat() == day and b["t"].strftime("%H:%M") >= "09:15"]
    if not today:
        return None
    opening = [b for b in today if b["t"].strftime("%H:%M") < "09:30"]
    or_formed = len(opening) == 3
    or_high = max(b["h"] for b in opening) if or_formed else None
    or_low = min(b["l"] for b in opening) if or_formed else None
    liq = _liquidity(today, or_high, or_low)
    pull = _pullback(today)
    t5, t15, t30 = _trend(today), _trend(_resample(done, 15)), _trend(_resample(done, 30))
    aligned = t5 == t15 == t30 and t5 in ("BULLISH", "BEARISH")
    setups = [s for s in (_side(liq), _side(pull)) if s]
    if not setups:
        decision = "NO TRADE (no completed-candle setup)"
    elif len(set(setups)) > 1:
        decision = "WAIT (setups conflict)"
    elif not aligned:
        decision = "WAIT (timeframes not aligned)"
    else:
        call = "CE" if setups[0] == "BULLISH" else "PE"
        decision = f"WAIT ({setups[0]} index setup; option data UNAVAILABLE, BUY {call} blocked)"
    return {"last": today[-1], "or": (or_low, or_high), "or_state": _or_state(today, or_high, or_low),
            "liq": liq, "pull": pull, "t5": t5, "t15": t15, "t30": t30,
            "aligned": aligned, "decision": decision}


def _report(day, as_of, result, label):
    b = result["last"]
    lo, hi = result["or"]
    or_text = f"{lo:,.2f}-{hi:,.2f}" if hi else "not formed"
    return "\n".join([
        f"NIFTY RESEARCH ANALYSIS [{label}]",
        f"Day / as-of (IST): {day} {as_of:%H:%M}",
        f"Latest completed 5m: {b['t']:%H:%M} open {b['o']:,.2f} high {b['h']:,.2f} low {b['l']:,.2f} close {b['c']:,.2f}",
        f"Opening range 09:15-09:30: {or_text} | state: {result['or_state']}",
        f"Liquidity trap: {result['liq']}",
        f"Trend pullback (5m): {result['pull']}",
        f"Trend 5m / 15m / 30m: {result['t5']} / {result['t15']} / {result['t30']} | MTF aligned: {result['aligned']}",
        "Option chain / IV / strike and expiry: UNAVAILABLE (not in store)",
        f"DECISION: {result['decision']}",
        "Source: app 5m candle store, completed bars only, flat placeholders excluded.",
    ])


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    day = argv[0]
    bars = _history(day) + _read_day(day)
    if "--sweep" in argv:
        today = [b for b in bars if b["t"].date().isoformat() == day]
        tally = Counter()
        print(f"NIFTY RESEARCH SWEEP [HISTORICAL TEST] {day}")
        for b in today:
            as_of = b["t"] + BAR
            if as_of.strftime("%H:%M") < "09:40" or as_of.strftime("%H:%M") > "15:10":
                continue
            r = analyse(day, as_of, bars)
            tally[r["decision"].split(" (")[0]] += 1
            print(f"{as_of:%H:%M} | OR {r['or_state']} | liq {r['liq'].split(' (')[0]} | "
                  f"pull {r['pull']} | MTF {r['aligned']} | {r['decision']}")
        print("Totals:", dict(tally))
        return 0
    hh_mm = argv[1]
    as_of = datetime.fromisoformat(f"{day}T{hh_mm}:00+05:30")
    result = analyse(day, as_of, bars)
    if result is None:
        print(f"NO COMPLETED BARS for {day} by {hh_mm} IST")
        return 1
    label = "HISTORICAL TEST" if "--historical" in argv else "STORE SNAPSHOT, NOT VERIFIED LIVE"
    print(_report(day, as_of, result, label))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
