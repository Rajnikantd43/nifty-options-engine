"""Deterministic structure detectors for the CLAUDE PAPER DESK.

Inputs: NIFTY 5-minute bars from the history files (C:/NiftyData/history/index) for past
sessions, and the app candle store (data/<day>/candles_5m.csv, own date only) for the
recent sessions. Real bars only: nothing stamped after 15:10 is used.

Timeframes: 5m (execution), 15m and 60m (context, resampled from 5m, anchored at 09:15,
a bucket completes when its last 5m bar closes). Daily context is in static_context.json.

Detectors (objective, all reported with timestamps and status):
- Swings: pivot high/low with k bars each side (k=3).
- Structure: BOS and CHoCH against the last swing. Trend = rising/falling swing highs AND lows.
- FVG: 3-bar gap (bull: low[i] > high[i-2]; bear: high[i] < low[i-2]) of at least
  MIN_GAP points. Status: open, or filled once price trades back through the zone.
- Supply / demand: impulse body > 1.5 x ATR14 (5m). Zone = base candle plus impulse range.
  Status: fresh, or tested once price returns into it.
- Fibonacci: from the last confirmed swing low to swing high (or the reverse), retracements
  0.382/0.5/0.618 and extensions 1.0/1.272/1.618 of that leg.

Interpretations where the spec was silent (stated for review):
* ATR14 is a simple mean of true range over the last 14 bars.
* Swings are confirmed only k bars after they form (no lookahead in the status fields).
* FVG minimum gap is 5 points on 5m and 10 points on 15m and 60m.

    .venv\\Scripts\\python.exe scripts\\claude_structure.py 2026-10-15 --as-of 10:30
"""

import csv
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402
DATA = data_root()
HISTORY = Path("C:/NiftyData/history/index")
LAST_REAL = "15:10"
ANCHOR_MIN = 9 * 60 + 15
K = 3
MIN_GAP = {5: 5.0, 15: 10.0, 60: 10.0}
# Forward scans (FVG fill, supply/demand tests) are O(n^2): analyse only the last few sessions.
LOOKBACK_SESSIONS = 4


@dataclass
class Bar:
    start: datetime
    o: float
    h: float
    l: float
    c: float


def _real(start):
    return "09:15" <= start.strftime("%H:%M") <= LAST_REAL


def load_5m(upto_day, store_root=None, history_dir=None):
    """Real 5m bars strictly before upto_day plus today's store bars up to upto_day (inclusive)."""
    store_root = store_root or DATA
    history_dir = history_dir or HISTORY
    bars = {}
    for path in sorted(Path(history_dir).glob("NIFTY_5m_*.csv")):
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                s = datetime.fromisoformat(row["timestamp"]).replace(tzinfo=None)
                if s.strftime("%Y-%m-%d") > upto_day or not _real(s):
                    continue
                bars[s] = Bar(s, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
    store_days = set()
    for path in sorted(Path(store_root).glob("*/candles_5m.csv")):
        day = path.parent.name
        if day > upto_day:
            continue
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                s = datetime.fromisoformat(row["timestamp"]).replace(tzinfo=None)
                if s.strftime("%Y-%m-%d") != day or not _real(s):
                    continue
                store_days.add(day)
                bars[s] = Bar(s, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
    return [bars[k] for k in sorted(bars)]


def resample(bars, minutes):
    """Aggregate 5m bars into minutes-wide buckets anchored at 09:15. Returns (bars, complete flags)."""
    buckets = []
    key = None
    for b in bars:
        mod = b.start.hour * 60 + b.start.minute - ANCHOR_MIN
        k = (b.start.date(), mod // minutes)
        if k != key:
            buckets.append({"start": b.start, "o": b.o, "h": b.h, "l": b.l, "c": b.c, "last": b.start})
            key = k
        else:
            x = buckets[-1]
            x["h"], x["l"], x["c"], x["last"] = max(x["h"], b.h), min(x["l"], b.l), b.c, b.start
    out = []
    for x in buckets:
        out.append(Bar(x["start"], x["o"], x["h"], x["l"], x["c"]))
    return out


def atr(bars, n=14):
    trs = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b.h - b.l)
        else:
            p = bars[i - 1].c
            trs.append(max(b.h - b.l, abs(b.h - p), abs(b.l - p)))
    out = []
    for i in range(len(trs)):
        w = trs[max(0, i - n + 1): i + 1]
        out.append(sum(w) / len(w))
    return out


def swings(bars, k=K):
    """Confirmed swing pivots. A pivot at i is known only from bar i+k onward."""
    found = []
    for i in range(k, len(bars) - k):
        win = bars[i - k: i + k + 1]
        if bars[i].h == max(b.h for b in win) and bars[i].h > bars[i + 1].h:
            found.append({"kind": "H", "i": i, "price": bars[i].h, "time": bars[i].start, "known_at": i + k})
        if bars[i].l == min(b.l for b in win) and bars[i].l < bars[i + 1].l:
            found.append({"kind": "L", "i": i, "price": bars[i].l, "time": bars[i].start, "known_at": i + k})
    found.sort(key=lambda s: s["i"])
    return found


def structure_events(bars, sw):
    """BOS / CHoCH: a close beyond the last confirmed swing high or low, labelled by trend state."""
    events = []
    broken = set()
    for i, b in enumerate(bars):
        known = [s for s in sw if s["known_at"] <= i]
        highs = [s for s in known if s["kind"] == "H"]
        lows = [s for s in known if s["kind"] == "L"]
        if len(highs) < 2 or len(lows) < 2:
            continue
        up = highs[-1]["price"] > highs[-2]["price"] and lows[-1]["price"] > lows[-2]["price"]
        dn = highs[-1]["price"] < highs[-2]["price"] and lows[-1]["price"] < lows[-2]["price"]
        trend = "up" if up else "down" if dn else "range"
        if b.c > highs[-1]["price"] and ("H", highs[-1]["i"]) not in broken:
            label = "BOS_UP" if trend == "up" else "CHOCH_UP" if trend == "down" else "BREAK_UP"
            events.append({"label": label, "time": b.start, "price": highs[-1]["price"], "trend_before": trend})
            broken.add(("H", highs[-1]["i"]))
        if b.c < lows[-1]["price"] and ("L", lows[-1]["i"]) not in broken:
            label = "BOS_DOWN" if trend == "down" else "CHOCH_DOWN" if trend == "up" else "BREAK_DOWN"
            events.append({"label": label, "time": b.start, "price": lows[-1]["price"], "trend_before": trend})
            broken.add(("L", lows[-1]["i"]))
    return events


def fvgs(bars, min_gap):
    """3-bar fair value gaps with status open / filled (price traded back through the zone)."""
    out = []
    for i in range(2, len(bars)):
        a, b, c = bars[i - 2], bars[i - 1], bars[i]
        if c.l > a.h and c.l - a.h >= min_gap:
            zone = (a.h, c.l)
            status = "open"
            for x in bars[i + 1:]:
                if x.l <= zone[0]:
                    status = "filled"
                    break
            out.append({"kind": "bull", "zone": zone, "time": c.start, "status": status})
        if c.h < a.l and a.l - c.h >= min_gap:
            zone = (c.h, a.l)
            status = "open"
            for x in bars[i + 1:]:
                if x.h >= zone[1]:
                    status = "filled"
                    break
            out.append({"kind": "bear", "zone": zone, "time": c.start, "status": status})
    return out


def supply_demand(bars, atr_series):
    """Impulse bodies > 1.5 x ATR14 with the base candle. Status fresh / tested."""
    out = []
    for i in range(1, len(bars)):
        b = bars[i]
        body = abs(b.c - b.o)
        if body <= 1.5 * atr_series[i]:
            continue
        base = bars[i - 1]
        bull = b.c > b.o
        zone = (min(base.l, b.l), max(base.h, b.h))
        status = "fresh"
        for x in bars[i + 1:]:
            if x.l <= zone[1] and x.h >= zone[0]:
                status = "tested"
                break
        out.append({"kind": "demand" if bull else "supply", "zone": zone, "time": b.start,
                    "body": round(body, 1), "status": status})
    return out


def fib_levels(bars, sw):
    """Fib retracement and extension of the last confirmed leg (swing low to high, or the reverse)."""
    highs = [s for s in sw if s["kind"] == "H"]
    lows = [s for s in sw if s["kind"] == "L"]
    if not highs or not lows:
        return None
    hi, lo = highs[-1], lows[-1]
    if hi["i"] > lo["i"]:
        leg = ("up", lo["price"], hi["price"])
    else:
        leg = ("down", hi["price"], lo["price"])
    direction, a, b = leg
    rng = abs(b - a)
    if direction == "up":
        retr = {r: round(b - rng * r, 2) for r in (0.382, 0.5, 0.618)}
        ext = {e: round(b + rng * (e - 1), 2) for e in (1.0, 1.272, 1.618)}
    else:
        retr = {r: round(b + rng * r, 2) for r in (0.382, 0.5, 0.618)}
        ext = {e: round(b - rng * (e - 1), 2) for e in (1.0, 1.272, 1.618)}
    return {"direction": direction, "from": a, "to": b, "retracement": retr, "extension": ext}


def analyse(day, as_of, store_root=None, history_dir=None):
    bars = [b for b in load_5m(day, store_root, history_dir)
            if b.start.strftime("%Y-%m-%d") < day or (b.start.strftime("%Y-%m-%d") == day and
                                                      b.start.strftime("%H:%M") <= as_of)]
    sessions = sorted({b.start.date() for b in bars})[-LOOKBACK_SESSIONS:]
    bars = [b for b in bars if b.start.date() in sessions]
    today = [b for b in bars if b.start.strftime("%Y-%m-%d") == day]
    if not today:
        return {"status": "no bars today yet"}
    a5 = atr(bars)
    sw5 = swings(bars)
    sd = supply_demand(bars, a5)
    fv5 = fvgs(bars, MIN_GAP[5])
    # Keep only zones from the last two sessions: older ones clutter the chart and rarely matter intraday.
    dates = sorted({b.start.date() for b in bars})
    recent_from = dates[-2] if len(dates) >= 2 else dates[0]
    sd = [z for z in sd if z["time"].date() >= recent_from]
    fv5 = [f for f in fv5 if f["time"].date() >= recent_from]
    out = {"day": day, "as_of": as_of, "bars5": len(bars)}
    for minutes in (5, 15, 60):
        tf = bars if minutes == 5 else resample(bars, minutes)
        sw = sw5 if minutes == 5 else swings(tf, k=2)
        ev = structure_events(tf, sw)
        fv = fv5 if minutes == 5 else [f for f in fvgs(tf, MIN_GAP[minutes]) if f["time"].date() >= recent_from]
        out[f"{minutes}m"] = {
            "bars": len(tf),
            "last_swings": [f"{s['time'].strftime('%d-%H:%M')} {s['kind']} {s['price']}" for s in sw[-6:]],
            "structure_events_today": [f"{e['time'].strftime('%H:%M')} {e['label']} {e['price']}"
                                       for e in ev if e["time"].strftime("%Y-%m-%d") == day][-5:],
            "open_fvgs_last": [f"{f['time'].strftime('%H:%M')} {f['kind']} {f['zone'][0]:.1f}-{f['zone'][1]:.1f} {f['status']}"
                               for f in fv if f["status"] == "open"][-4:],
            "fib": fib_levels(tf, sw),
        }
    out["supply_demand_last"] = [f"{z['time'].strftime('%H:%M')} {z['kind']} {z['zone'][0]:.1f}-{z['zone'][1]:.1f} {z['status']}"
                                 for z in sd][-4:]
    return out


def main(argv):
    day = argv[1]
    as_of = argv[argv.index("--as-of") + 1] if "--as-of" in argv else "15:10"
    result = analyse(day, as_of)
    print(json.dumps(result, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
