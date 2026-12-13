"""Candle-by-candle "as-of" table for one recorded session (hypothesis GENERATION only).

    python -m research.daywalk 2026-10-12 [--print]

For every 5-minute analysis cycle it joins what was KNOWN at that moment
(engine snapshot: regime, structure, VWAP, RSI, MACD, levels, VIX, PCR, OI changes,
max-OI strikes, ATM IV, straddle, option bias; front-month futures volume and OI;
engine candidate/decision) with what happened NEXT (NIFTY spot +15/+30/+60 min,
max favourable/adverse move up and down within 60 min). Outcome columns are
prefixed `fwd_` so a reader can study the state first and the outcome after.

Writes data/research/daywalk/<day>.csv. Three days can only suggest hypotheses;
every hypothesis must be pre-registered and tested on the multi-year history.
"""

import csv
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FUT = Path(r"C:\NiftyData\history\futures_live\NSE_FO_48704_5m.csv")
UNDERLYING = "NSE_INDEX|Nifty 50"
STATE = ["regime", "structure", "spot", "distance_from_vwap_atr", "rsi", "macd_histogram", "atr",
         "day_open", "day_high", "day_low", "previous_day_high", "previous_day_low", "previous_day_close",
         "opening_range_high", "opening_range_low", "nearest_support", "nearest_resistance", "failed_breakout",
         "retest", "consolidating", "vix", "vix_change_percent", "pcr_oi", "pcr_oi_change", "call_oi_change",
         "put_oi_change", "max_call_oi_strike", "max_put_oi_strike", "max_call_oi_addition",
         "max_put_oi_addition", "atm_iv", "atm_straddle", "call_oi_reading", "put_oi_reading", "option_bias"]


def rows(path):
    if not Path(path).exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def f(value):
    try:
        return float(value) if value not in ("", None) else None
    except ValueError:
        return None


def futures_by_bar(day):
    bars = defaultdict(dict)
    sessions = defaultdict(list)
    for r in rows(FUT):
        t = datetime.fromisoformat(r["timestamp"])
        bars[t.date().isoformat()][t.strftime("%H:%M")] = r
        sessions[t.date().isoformat()].append(r)
    prior = sorted(d for d in bars if d < day)[-10:]
    tod = {slot: statistics.median([f(bars[d][slot]["volume"]) for d in prior if slot in bars[d]] or [0])
           for slot in bars.get(day, {})}
    return bars.get(day, {}), tod


def build(day):
    data = ROOT / "data" / day
    snaps = rows(data / "market_snapshots.csv")
    signals = {r["candle_start"]: r for r in rows(data / "signals.csv")}
    minute = {}
    for r in rows(data / "candles_1m.csv"):
        if r.get("instrument_key") == UNDERLYING:
            minute[datetime.fromisoformat(r["timestamp"])] = (f(r["high"]), f(r["low"]), f(r["close"]))
    fut, tod = futures_by_bar(day)
    fut_open_oi = f(fut[min(fut)]["oi"]) if fut else None
    out = []
    for s in snaps:
        start = datetime.fromisoformat(s["candle_start"])
        if start.date().isoformat() != day:
            continue
        t = start + timedelta(minutes=5)                 # bar close = when the cycle saw it
        spot = f(s["spot"])
        row = {"time": start.strftime("%H:%M")}
        row.update({k: s.get(k) for k in STATE})
        slot = start.strftime("%H:%M")
        fb = fut.get(slot)
        if fb:
            prev = fut.get((start - timedelta(minutes=5)).strftime("%H:%M"))
            row["fut_close"] = f(fb["close"])
            row["fut_basis"] = round(f(fb["close"]) - spot, 2) if spot else None
            row["fut_vol"] = f(fb["volume"])
            row["fut_rvol"] = round(f(fb["volume"]) / tod[slot], 2) if tod.get(slot) else None
            row["fut_oi_chg_bar"] = round(f(fb["oi"]) - f(prev["oi"]), 0) if prev and fb["oi"] and prev["oi"] else None
            row["fut_oi_chg_day_pct"] = round((f(fb["oi"]) / fut_open_oi - 1) * 100, 3) if fut_open_oi else None
        sig = signals.get(s["candle_start"], {})
        row.update(candidate=sig.get("candidate"), bull=sig.get("bullish_score"), bear=sig.get("bearish_score"),
                   decision=sig.get("final_decision"), ai=sig.get("ai_decision"))
        for minutes in (15, 30, 60):
            bar = minute.get(t + timedelta(minutes=minutes - 1))
            row[f"fwd_{minutes}m"] = round(bar[2] - spot, 2) if bar and spot else None
        window = [v for k, v in minute.items() if t <= k < t + timedelta(minutes=60)]
        if window and spot:
            row["fwd_max_up_60m"] = round(max(v[0] for v in window) - spot, 2)
            row["fwd_max_down_60m"] = round(spot - min(v[1] for v in window), 2)
        out.append(row)
    return out


def main(argv):
    day = argv[0]
    table = build(day)
    folder = ROOT / "data" / "research" / "daywalk"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day}.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(table[0]))
        writer.writeheader()
        writer.writerows(table)
    print(f"{len(table)} cycles -> {path}")
    if "--print" in argv:
        cols = ["time", "spot", "regime", "structure", "distance_from_vwap_atr", "rsi", "vix", "vix_change_percent",
                "pcr_oi", "pcr_oi_change", "call_oi_change", "put_oi_change", "max_call_oi_strike",
                "max_put_oi_strike", "atm_iv", "option_bias", "fut_rvol", "fut_oi_chg_bar", "fut_oi_chg_day_pct",
                "fut_basis", "candidate", "decision", "fwd_15m", "fwd_30m", "fwd_60m", "fwd_max_up_60m",
                "fwd_max_down_60m"]
        short = {"distance_from_vwap_atr": "vwapATR", "vix_change_percent": "vix%", "pcr_oi_change": "dPCR",
                 "call_oi_change": "dCallOI", "put_oi_change": "dPutOI", "max_call_oi_strike": "maxC",
                 "max_put_oi_strike": "maxP", "option_bias": "bias", "fut_oi_chg_bar": "fOIbar",
                 "fut_oi_chg_day_pct": "fOIday%", "fut_rvol": "fRVOL", "fut_basis": "basis",
                 "fwd_max_up_60m": "up60", "fwd_max_down_60m": "dn60"}
        print("|".join(short.get(c, c) for c in cols))
        for r in table:
            vals = []
            for c in cols:
                v = r.get(c)
                if isinstance(v, str):
                    try:
                        v = round(float(v), 2)
                    except ValueError:
                        v = v[:10]
                vals.append(str(v) if v is not None else "")
            print("|".join(vals))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
