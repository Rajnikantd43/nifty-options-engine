"""Quantitative snapshot of the NIFTY session for the CLAUDE PAPER desk.

Reads only local files written by the running app (no network, no broker):
  * 5-minute index candles: C:/NiftyData/history/index (history) + data/<day>/candles_5m.csv (live)
  * option chain snapshots: data/<day>/option_chain.csv
Decisions use continuous-trading candles (09:15-15:10) that are CLOSED. The daily
close of a past session is its last printed bar (closing-auction price).

    python scripts/claude_market_report.py [YYYY-MM-DD]     -> prints JSON
"""

import csv
import glob
import json
import math
import sys
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402
from scripts.claude_desk_state import audit as audit_desk
KEY = "NSE_INDEX|Nifty 50"


def load_bars(chart_json=None):
    """History from C:/NiftyData; recent candles from the Upstox chart export when given
    (a JSON list of [unix_time, open, high, low, close]), otherwise from the app's files."""
    bars = {}
    for path in sorted(glob.glob(r"C:\NiftyData\history\index\NIFTY_5m_*.csv")):
        with open(path) as f:
            for r in csv.DictReader(f):
                bars[r["timestamp"][:16]] = [float(r[k]) for k in ("open", "high", "low", "close")]
    if chart_json:
        for t, o, h, l, c in json.loads(Path(chart_json).read_text()):
            key = datetime.fromtimestamp(t, IST).strftime("%Y-%m-%dT%H:%M")
            bars[key] = [o, h, l, c]
        return OrderedDict(sorted(bars.items()))
    for path in sorted(glob.glob(str(data_root() / "2026-*" / "candles_5m.csv"))):
        with open(path) as f:
            for r in csv.DictReader(f):
                if r["instrument_key"] == KEY and r.get("closed", "true") == "true":
                    bars[r["timestamp"][:16]] = [float(r[k]) for k in ("open", "high", "low", "close")]
    return OrderedDict(sorted(bars.items()))


def ema(xs, n):
    k, e, out = 2 / (n + 1), None, []
    for x in xs:
        e = x if e is None else k * x + (1 - k) * e
        out.append(e)
    return out


def rma(xs, n):
    e, out = None, []
    for x in xs:
        e = x if e is None else (e * (n - 1) + x) / n
        out.append(e)
    return out


def indicators(b, bars_per_year):
    o, h, l, c = ([x[i] for x in b] for i in range(4))
    n = len(c)
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, n)]
    atr14 = rma(tr, 14)
    e9, e20, e50 = ema(c, 9), ema(c, 20), ema(c, 50)
    macd = [a - b2 for a, b2 in zip(ema(c, 12), ema(c, 26))]
    sig = ema(macd, 9)
    ch = [0] + [c[i] - c[i - 1] for i in range(1, n)]
    g, ls = rma([max(x, 0) for x in ch], 14), rma([max(-x, 0) for x in ch], 14)
    rsi = 100 if ls[-1] == 0 else 100 - 100 / (1 + g[-1] / ls[-1])
    up = [0] + [max(h[i] - h[i - 1], 0) if h[i] - h[i - 1] > l[i - 1] - l[i] else 0 for i in range(1, n)]
    dn = [0] + [max(l[i - 1] - l[i], 0) if l[i - 1] - l[i] > h[i] - h[i - 1] else 0 for i in range(1, n)]
    trs, pdi, mdi = rma(tr, 14), rma(up, 14), rma(dn, 14)
    dx = [100 * abs(p - m) / (p + m) if p + m else 0 for p, m in zip([100 * a / t for a, t in zip(pdi, trs)], [100 * a / t for a, t in zip(mdi, trs)])]
    adx = rma(dx, 14)[-1]
    w = c[-20:]
    mid = sum(w) / 20
    sd = math.sqrt(sum((x - mid) ** 2 for x in w) / 20)
    hh, ll = max(h[-14:]), min(l[-14:])
    stoch_k = 100 * (c[-1] - ll) / (hh - ll) if hh > ll else 50
    tp = [(a + b2 + d) / 3 for a, b2, d in zip(h, l, c)]
    tpm = sum(tp[-20:]) / 20
    md = sum(abs(x - tpm) for x in tp[-20:]) / 20
    cci = (tp[-1] - tpm) / (0.015 * md) if md else 0
    rets = [math.log(c[i] / c[i - 1]) for i in range(n - 30, n)]
    mu = sum(rets) / len(rets)
    rv = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(bars_per_year) * 100
    # SuperTrend 10,3 (TradingView logic)
    atr10 = rma(tr, 10)
    up0 = dn0 = st0 = None
    d = 1
    for i in range(n):
        hl2 = (h[i] + l[i]) / 2
        ub, lb = hl2 - 3 * atr10[i], hl2 + 3 * atr10[i]
        if up0 is not None:
            ub = ub if (ub > up0 or c[i - 1] < up0) else up0
            lb = lb if (lb < dn0 or c[i - 1] > dn0) else dn0
            d = (-1 if c[i] > lb else 1) if st0 == dn0 else (1 if c[i] < ub else -1)
        st0 = ub if d == -1 else lb
        up0, dn0 = ub, lb
    return dict(close=c[-1], ema9=round(e9[-1], 1), ema20=round(e20[-1], 1), ema50=round(e50[-1], 1),
                ema20_slope=round((e20[-1] - e20[-4]) / 3, 2), rsi=round(rsi, 1),
                macd=round(macd[-1], 2), macd_signal=round(sig[-1], 2), macd_hist=round(macd[-1] - sig[-1], 2),
                macd_hist_prev=round(macd[-2] - sig[-2], 2), adx=round(adx, 1), atr=round(atr14[-1], 1),
                bb=[round(mid - 2 * sd, 1), round(mid, 1), round(mid + 2 * sd, 1)],
                keltner=[round(e20[-1] - 2 * atr10[-1], 1), round(e20[-1] + 2 * atr10[-1], 1)],
                donchian20=[min(l[-20:]), max(h[-20:])], stoch_k=round(stoch_k, 1), cci=round(cci, 1),
                roc9=round(100 * (c[-1] / c[-10] - 1), 3), mom10=round(c[-1] - c[-11], 1),
                realized_vol_annual_pct=round(rv, 1), supertrend=round(st0, 1), supertrend_dir="up" if d == -1 else "down")


def resample(items, minutes):
    out = OrderedDict()
    for k, (o, h, l, c) in items:
        m = int(k[11:13]) * 60 + int(k[14:16]) - 555
        key = k[:10] if minutes == "D" else f"{k[:10]}-{m // minutes}"
        if key in out:
            out[key] = [out[key][0], max(out[key][1], h), min(out[key][2], l), c]
        else:
            out[key] = [o, h, l, c]
    return list(out.values())


def bias(ind):
    votes = [ind["close"] > ind["ema20"], ind["ema20_slope"] > 0, ind["ema20"] > ind["ema50"],
             ind["rsi"] > 50, ind["macd_hist"] > 0, ind["supertrend_dir"] == "up"]
    s = sum(votes)
    return f"{s}/6 {'BULL' if s >= 5 else 'BEAR' if s <= 1 else 'MIXED'}"


def swings(b, k=3):
    piv = []
    for i in range(k, len(b) - k):
        w = b[i - k:i + k + 1]
        if b[i][2] == max(x[2] for x in w) and b[i][2] > b[i + 1][2]:
            piv.append(("H", i, b[i][2]))
        if b[i][3] == min(x[3] for x in w) and b[i][3] < b[i + 1][3]:
            piv.append(("L", i, b[i][3]))
    return sorted(piv, key=lambda p: p[1])


# Measured 60-minute outcomes on NIFTY 5m, IS 2022-01..2026-01 (docs/STRATEGY_LAB.md, feature study F1).
# hit = share of events where the next 60 min moved in the textbook direction; mean in index points.
F1 = {
    "fvg_new": ("49.8%", "+1.2 pts [+0.2, +2.2]", "continuation, far below the 9-pt option cost"),
    "range_breakout_20": ("50.0%", "+1.6 pts [-0.5, +3.8]", "coin flip"),
    "liquidity_sweep": ("47.8% as reversal", "-2.2 pts [-4.2, -0.3] as reversal", "tends to CONTINUE through the swept level"),
    "rsi_extreme": ("47.7% as reversal", "-3.7 pts [-6.9, -0.5] as reversal", "tends to CONTINUE, not reverse"),
    "ema_cross_9_21": ("48.3%", "+0.8 pts [-0.8, +2.4]", "coin flip"),
    "macd_cross": ("48.5%", "0.0 pts [-1.1, +1.1]", "coin flip"),
}
BASELINE = "median |60-min move| 23 pts, mean 34 pts"


def patterns(allc, n_today):
    """Events on the last 3 CLOSED candles, plus active multi-swing patterns, with measured odds where F1 has them."""
    b, out = allc[-150:], []
    n = len(b)
    c = [x[3] for x in b]
    piv = swings(b)
    tol = 0.6 * indicators(b, 72 * 252)["atr"]
    recent = range(n - 3, n)
    # range breakout of the prior 20 candles
    for i in recent:
        hi, lo = max(x[1] for x in b[i - 20:i]), min(x[2] for x in b[i - 20:i])
        if c[i] > hi or c[i] < lo:
            out.append({"pattern": f"20-candle range breakout {'UP' if c[i] > hi else 'DOWN'} (close {c[i]} vs {lo}-{hi})", "odds": F1["range_breakout_20"]})
    # liquidity sweep of the latest confirmed swing
    for i in recent:
        hs = [p for p in piv if p[0] == "H" and p[1] + 3 < i]
        ls = [p for p in piv if p[0] == "L" and p[1] + 3 < i]
        if hs and b[i][1] >= hs[-1][2] + 2 and c[i] < hs[-1][2]:
            out.append({"pattern": f"liquidity sweep of swing high {hs[-1][2]} (wick {b[i][1]})", "odds": F1["liquidity_sweep"]})
        if ls and b[i][2] <= ls[-1][2] - 2 and c[i] > ls[-1][2]:
            out.append({"pattern": f"liquidity sweep of swing low {ls[-1][2]} (wick {b[i][2]})", "odds": F1["liquidity_sweep"]})
    # new fair value gap
    for i in recent:
        if b[i][2] > b[i - 2][1] + 5:
            out.append({"pattern": f"new bullish FVG {b[i - 2][1]}-{b[i][2]}", "odds": F1["fvg_new"]})
        if b[i][1] < b[i - 2][2] - 5:
            out.append({"pattern": f"new bearish FVG {b[i][1]}-{b[i - 2][2]}", "odds": F1["fvg_new"]})
    # EMA 9/21 cross, MACD cross, RSI extreme cross on the latest candle
    e9, e21 = ema(c, 9), ema(c, 21)
    if (e9[-1] > e21[-1]) != (e9[-2] > e21[-2]):
        out.append({"pattern": f"EMA 9/21 cross {'UP' if e9[-1] > e21[-1] else 'DOWN'}", "odds": F1["ema_cross_9_21"]})
    m = [a - b2 for a, b2 in zip(ema(c, 12), ema(c, 26))]
    s = ema(m, 9)
    if (m[-1] > s[-1]) != (m[-2] > s[-2]):
        out.append({"pattern": f"MACD cross {'UP' if m[-1] > s[-1] else 'DOWN'}", "odds": F1["macd_cross"]})
    def rsi_at(k):
        ch = [0] + [c[j] - c[j - 1] for j in range(1, k + 1)]
        g, l = rma([max(x, 0) for x in ch], 14), rma([max(-x, 0) for x in ch], 14)
        return 100 if l[-1] == 0 else 100 - 100 / (1 + g[-1] / l[-1])
    r1, r0 = rsi_at(n - 1), rsi_at(n - 2)
    if (r1 < 30 <= r0) or (r1 > 70 >= r0):
        out.append({"pattern": f"RSI crossed {'below 30' if r1 < 30 else 'above 70'} ({r1:.1f})", "odds": F1["rsi_extreme"]})
    # structure: BOS / CHOCH on the latest candle
    hs = [p for p in piv if p[0] == "H" and p[1] + 3 < n - 1]
    ls = [p for p in piv if p[0] == "L" and p[1] + 3 < n - 1]
    trend = "down" if len(hs) >= 2 and len(ls) >= 2 and hs[-1][2] < hs[-2][2] and ls[-1][2] < ls[-2][2] else "up" if len(hs) >= 2 and len(ls) >= 2 and hs[-1][2] > hs[-2][2] and ls[-1][2] > ls[-2][2] else "mixed"
    if hs and c[-1] > hs[-1][2] >= c[-2]:
        out.append({"pattern": f"{'CHOCH' if trend == 'down' else 'BOS'} UP: close above swing high {hs[-1][2]}", "odds": ("not measured", "-", "no probability claimed")})
    if ls and c[-1] < ls[-1][2] <= c[-2]:
        out.append({"pattern": f"{'CHOCH' if trend == 'up' else 'BOS'} DOWN: close below swing low {ls[-1][2]}", "odds": ("not measured", "-", "no probability claimed")})
    # double / triple top-bottom among the last 6 swing highs / lows (equal within tol)
    for kind, arr in (("top", [p for p in piv if p[0] == "H"][-6:]), ("bottom", [p for p in piv if p[0] == "L"][-6:])):
        if len(arr) >= 2:
            eq = [p for p in arr if abs(p[2] - arr[-1][2]) <= tol]
            if len(eq) >= 2 and eq[-1][1] - eq[0][1] >= 5:
                mid = b[eq[0][1]:eq[-1][1] + 1]
                neck = min(x[2] for x in mid) if kind == "top" else max(x[1] for x in mid)
                state = "confirmed" if (c[-1] < neck if kind == "top" else c[-1] > neck) else "forming"
                out.append({"pattern": f"{'triple' if len(eq) >= 3 else 'double'} {kind} ~{arr[-1][2]} ({state}, neckline {neck})", "odds": ("not measured", "-", "no probability claimed")})
    return {"structure_trend": trend, "events": out, "baseline": BASELINE}


def chain_metrics(day, spot):
    path = data_root() / day / "option_chain.csv"
    if not path.is_file():
        return {"available": False}
    rows = list(csv.DictReader(open(path)))
    if not rows:
        return {"available": False}
    ts = rows[-1]["timestamp"]
    snap = [r for r in rows if r["timestamp"] == ts]
    f = lambda r, k: float(r[k]) if r.get(k) not in (None, "") else 0.0
    strikes = sorted(snap, key=lambda r: float(r["strike"]))
    ce_oi, pe_oi = sum(f(r, "ce_oi") for r in snap), sum(f(r, "pe_oi") for r in snap)
    pain = min(((sum(f(r, "ce_oi") * max(0, float(x["strike"]) - float(r["strike"])) + f(r, "pe_oi") * max(0, float(r["strike"]) - float(x["strike"])) for r in snap), float(x["strike"])) for x in snap))[1]
    atm = min(strikes, key=lambda r: abs(float(r["strike"]) - spot))
    near = [r for r in strikes if abs(float(r["strike"]) - spot) <= 300]
    return {"available": True, "snapshot": ts, "expiry": snap[0]["expiry"], "chain_spot": f(snap[0], "spot"),
            "pcr_oi": round(pe_oi / ce_oi, 2) if ce_oi else None, "max_pain": pain,
            "call_wall": max(near, key=lambda r: f(r, "ce_oi"))["strike"], "put_wall": max(near, key=lambda r: f(r, "pe_oi"))["strike"],
            "call_oi_add": max(near, key=lambda r: f(r, "ce_oi_change"))["strike"], "put_oi_add": max(near, key=lambda r: f(r, "pe_oi_change"))["strike"],
            "atm": {"strike": atm["strike"], "ce_bid": f(atm, "ce_bid"), "ce_ask": f(atm, "ce_ask"), "ce_delta": f(atm, "ce_delta"), "ce_iv": f(atm, "ce_iv"),
                    "pe_bid": f(atm, "pe_bid"), "pe_ask": f(atm, "pe_ask"), "pe_delta": f(atm, "pe_delta"), "pe_iv": f(atm, "pe_iv"),
                    "ce_theta": f(atm, "ce_theta"), "pe_theta": f(atm, "pe_theta")},
            "straddle": round(f(atm, "ce_ask") + f(atm, "pe_ask"), 1)}


def main(day, chart_json=None, with_chain=False):
    allbars = load_bars(chart_json)
    days = sorted({k[:10] for k in allbars if k[:10] <= day})
    previous_days = [d for d in days if d < day]
    if not previous_days:
        print(json.dumps({"day": day, "status": "previous-session history missing", "desk_state": audit_desk(day)}))
        return
    prev = previous_days[-1]
    pbars = [v for k, v in allbars.items() if k.startswith(prev)]
    pcont = [v for k, v in allbars.items() if k.startswith(prev) and "09:15" <= k[11:16] <= "15:10"]
    if not pcont:
        print(json.dumps({"day": day, "status": "previous-session continuous bars missing", "desk_state": audit_desk(day)}))
        return
    cont = [(k, v) for k, v in allbars.items() if "09:15" <= k[11:16] <= "15:10" and k[:10] <= day]
    today = [(k, v) for k, v in cont if k.startswith(day)]
    PH, PL = max(x[1] for x in pcont), min(x[2] for x in pcont)
    PC, LTP = pbars[-1][3], pcont[-1][3]
    P = (PH + PL + PC) / 3
    out = {"day": day, "prev_day": prev, "bars_today": len(today), "desk_state": audit_desk(day),
           "prev": {"high": PH, "low": PL, "close_official": PC, "last_traded": LTP},
           "pivots": {k: round(v, 1) for k, v in dict(P=P, R1=2 * P - PL, S1=2 * P - PH, R2=P + PH - PL, S2=P - (PH - PL)).items()}}
    if not today:
        out["status"] = "no closed candles yet today"
        print(json.dumps(out, indent=1))
        return
    tb = [v for _, v in today]
    last_k, last = today[-1]
    out["last_closed_candle"] = {"start": last_k[11:16], "o": last[0], "h": last[1], "l": last[2], "c": last[3]}
    out["change_vs_prev_close"] = round(last[3] - PC, 1)
    out["gap"] = {"open": tb[0][0], "pts_vs_close": round(tb[0][0] - PC, 1), "pts_vs_last_traded": round(tb[0][0] - LTP, 1),
                  "filled": any(x[2] <= PC for x in tb) if tb[0][0] > PC else any(x[1] >= PC for x in tb)}
    if len(tb) >= 3:
        out["opening_range"] = {"high": max(x[1] for x in tb[:3]), "low": min(x[2] for x in tb[:3])}
    hi_i = max(range(len(tb)), key=lambda i: tb[i][1])
    lo_i = min(range(len(tb)), key=lambda i: tb[i][2])
    out["session"] = {"high": tb[hi_i][1], "high_at": today[hi_i][0][11:16], "low": tb[lo_i][2], "low_at": today[lo_i][0][11:16]}
    out["fib_session"] = {f"{q}": round(tb[hi_i][1] - (tb[hi_i][1] - tb[lo_i][2]) * q, 1) for q in (0.382, 0.5, 0.618)}
    allc = [v for _, v in cont]
    out["tf"] = {}
    for name, b, per_year in (("5m", allc, 72 * 252), ("15m", resample(cont, 15), 24 * 252),
                              ("60m", resample(cont, 60), 6 * 252), ("daily", resample(cont, "D"), 252)):
        ind = indicators(b, per_year)
        out["tf"][name] = {"bias": bias(ind), **ind}
    piv = swings(allc[-120:])
    lab, lh, ll = [], None, None
    for t, i, p in piv:
        if t == "H":
            lab.append(("HH" if lh is not None and p > lh else "LH" if lh is not None else "H", p)); lh = p
        else:
            lab.append(("HL" if ll is not None and p > ll else "LL" if ll is not None else "L", p)); ll = p
    out["structure_last6"] = [f"{a} {b}" for a, b in lab[-6:]]
    out["patterns"] = patterns(allc, len(today))
    out["source"] = "upstox chart export + C:/NiftyData history" if chart_json else "app candle files + C:/NiftyData history"
    out["options"] = chain_metrics(day, last[3]) if with_chain else {"available": False, "note": "not requested (use --chain only when an option call is needed)"}
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    args = sys.argv[1:]
    chart = args[args.index("--chart") + 1] if "--chart" in args else None
    positional = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--chart")]
    main(positional[0] if positional else date.today().isoformat(), chart, "--chain" in args)
