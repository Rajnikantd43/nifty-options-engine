"""Read-only NIFTY futures order flow per completed 5m bar (research only).

Reads the recorder's tick file for one day, classifies each traded volume
increment as buyer- or seller-initiated, and writes one row per 5m bar:
buy/sell volume, delta, cumulative volume delta (CVD) and mean top-5 depth
imbalance. Nothing feeds the engine, signals or risk. The tick file is never
modified.

    python scripts/futures_order_flow.py 2026-10-28

Assumptions (checked by eye on 28 Oct; not validated against exchange data):
* depth row = [bidQty, bidPrice, askQty, askPrice] (best level first).
* volume increment between frames = vtt delta; price from ltp.
* aggressor: trade at or above best ask -> buy; at or below best bid -> sell;
  otherwise the tick rule on the previous trade price.
* Instrument is the file NSE_FO_61471 for that day. Its contract (front-month
  or otherwise) is not named in the file and is NOT verified here.
"""

import csv
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TICKS = Path(r"C:\NiftyData\ticks")
BAR = timedelta(minutes=5)
OPEN_AT = (9, 15)


def _bucket(recv: datetime) -> datetime:
    base = recv.replace(hour=OPEN_AT[0], minute=OPEN_AT[1], second=0, microsecond=0)
    steps = (recv - base) // BAR
    return base + steps * BAR


def _frames(path: Path):
    prev_vtt, prev_ltp, prev_side = None, None, 0
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            ltp, vtt, depth = row.get("ltp"), row.get("vtt"), row.get("depth") or []
            if ltp is None or vtt is None:
                continue
            best = depth[0] if depth else None
            bid = best[1] if best and best[1] is not None else None
            ask = best[3] if best and len(best) > 3 and best[3] is not None else None
            imb = None
            levels = [d for d in depth[:5] if d[1] is not None and d[3] is not None]
            if levels:
                bq = sum(d[0] or 0 for d in levels)
                aq = sum(d[2] or 0 for d in levels)
                imb = (bq - aq) / (bq + aq) if bq + aq else None
            yield {"recv": datetime.fromisoformat(row["recv"]), "ltp": ltp, "vtt": vtt,
                   "bid": bid, "ask": ask, "imb": imb}


def _classify(frame, prev_ltp, prev_side):
    if frame["ask"] is not None and frame["ltp"] >= frame["ask"]:
        return 1
    if frame["bid"] is not None and frame["ltp"] <= frame["bid"]:
        return -1
    if prev_ltp is None or frame["ltp"] == prev_ltp:
        return prev_side
    return 1 if frame["ltp"] > prev_ltp else -1


def build(day: str) -> Path:
    path = TICKS / day / "NSE_FO_61471.jsonl"
    if not path.exists():
        raise SystemExit(f"no tick file for {day}: {path}")
    bars = {}
    prev_vtt = None
    prev_ltp = None
    prev_side = 0
    first_ltp = None
    for f in _frames(path):
        if first_ltp is None:
            first_ltp = f["ltp"]
        if prev_vtt is None:
            prev_vtt = f["vtt"]
        dv = f["vtt"] - prev_vtt
        prev_vtt = f["vtt"]
        side = _classify(f, prev_ltp, prev_side)
        prev_ltp, prev_side = f["ltp"], side
        key = _bucket(f["recv"])
        b = bars.setdefault(key, {"buy": 0, "sell": 0, "imb": [], "last": None, "frames": 0})
        if dv > 0:
            if side > 0:
                b["buy"] += dv
            else:
                b["sell"] += dv
        if f["imb"] is not None:
            b["imb"].append(f["imb"])
        b["last"] = f["ltp"]
        b["frames"] += 1
    out = ROOT / "data" / day / "futures_order_flow_5m.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    cvd = 0
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["bar_start_ist", "frames", "last_ltp", "buy_vol", "sell_vol", "delta", "cvd", "mean_depth_imbalance"])
        for key in sorted(bars):
            b = bars[key]
            delta = b["buy"] - b["sell"]
            cvd += delta
            imb = round(sum(b["imb"]) / len(b["imb"]), 3) if b["imb"] else ""
            w.writerow([key.isoformat(), b["frames"], b["last"], b["buy"], b["sell"], delta, cvd, imb])
    print(f"{day}: first ltp {first_ltp}, bars {len(bars)}, written {out}")
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(2)
    build(sys.argv[1])
