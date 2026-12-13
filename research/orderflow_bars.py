"""Per-5-minute order-flow features from the F3 tick recorder (hypothesis GENERATION only).

    python -m research.orderflow_bars 2026-10-13 [--print]

Input: C:\\NiftyData\\ticks\\<day>\\NSE_FO_<token>.jsonl, written live by
app/market_data/orderflow_recorder.py. Each frame is a feed SNAPSHOT (about one
per second), not every exchange trade: `vtt` is cumulative traded quantity, `ltp`
the last trade, `tbq`/`tsq` total resting buy/sell quantity, `depth` 5 levels of
[bid_qty, bid_price, ask_qty, ask_price].

Per bar (keyed by bar START, using frames whose receive time falls in the bar):
  vol          traded quantity (vtt difference; resets are rejected)
  delta_est    ESTIMATED aggressor delta: each frame's volume increment is signed by
               where ltp sits against the PREVIOUS frame's best bid/ask (>= ask buy,
               <= bid sell, otherwise the tick rule). Several trades can hide inside
               one increment, so this is an approximation, not true trade-by-trade delta.
  delta_ratio  delta_est / vol
  book_imb     mean (tbq - tsq) / (tbq + tsq) over frames
  top5_imb     mean (sum bid qty - sum ask qty) / total over the 5 levels
  spread_med   median best-ask minus best-bid
  oi_chg       OI at last frame minus OI at first frame
  frames, max_gap_s   data-quality columns: a bar with gaps is flagged, never filled

Writes data/research/orderflow/<day>.csv.
"""

import csv
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TICKS = Path(r"C:\NiftyData\ticks")
SESSION = ("09:15", "15:30")


def recorded_token(day):
    """The front-month future the recorder actually wrote that day (it rolls 3 days
    before expiry, e.g. Oct -> Nov around 24 Oct). Largest file wins if two exist."""
    files = sorted((TICKS / day).glob("NSE_FO_*.jsonl"), key=lambda p: p.stat().st_size, reverse=True)
    if not files:
        raise FileNotFoundError(f"no recorded futures ticks for {day}")
    return files[0].stem


def frames(day, token=None):
    path = TICKS / day / f"{token or recorded_token(day)}.jsonl"
    out = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                r = json.loads(line)
                r["t"] = datetime.fromisoformat(r["recv"])
                out.append(r)
            except (ValueError, KeyError):
                continue                       # a torn last line is skipped, never repaired
    out.sort(key=lambda r: r["t"])
    return out


def _best(depth):
    try:
        bid, ask = depth[0][1], depth[0][3]
        return (bid, ask) if bid and ask and ask > bid else (None, None)
    except (TypeError, IndexError):
        return None, None


def bars(day, token=None):
    data = frames(day, token)
    grouped = defaultdict(list)
    for r in data:
        clock = r["t"].strftime("%H:%M")
        if SESSION[0] <= clock < SESSION[1]:
            start = r["t"].replace(minute=r["t"].minute - r["t"].minute % 5, second=0, microsecond=0)
            grouped[start].append(r)
    out, prev = [], None
    last_tick_sign = 0
    for start in sorted(grouped):
        rs = grouped[start]
        vol = delta = 0.0
        for r in rs:
            if prev is not None and r.get("vtt") is not None and prev.get("vtt") is not None:
                inc = r["vtt"] - prev["vtt"]
                if inc > 0:
                    bid, ask = _best(prev.get("depth"))
                    ltp, pltp = r.get("ltp"), prev.get("ltp")
                    if bid is not None and ltp is not None and ltp >= ask:
                        sign = 1
                    elif bid is not None and ltp is not None and ltp <= bid:
                        sign = -1
                    elif ltp is not None and pltp is not None and ltp != pltp:
                        sign = 1 if ltp > pltp else -1
                    else:
                        sign = last_tick_sign
                    last_tick_sign = sign or last_tick_sign
                    vol += inc
                    delta += sign * inc
            prev = r
        books = [(r["tbq"] - r["tsq"]) / (r["tbq"] + r["tsq"]) for r in rs
                 if r.get("tbq") is not None and r.get("tsq") is not None and (r["tbq"] + r["tsq"]) > 0]
        tops, spreads = [], []
        for r in rs:
            d = r.get("depth") or []
            bq = sum(x[0] or 0 for x in d if x and x[0] is not None)
            aq = sum(x[2] or 0 for x in d if x and x[2] is not None)
            if bq + aq > 0:
                tops.append((bq - aq) / (bq + aq))
            bid, ask = _best(d)
            if bid is not None:
                spreads.append(ask - bid)
        gaps = [(b["t"] - a["t"]).total_seconds() for a, b in zip(rs, rs[1:])]
        ois = [r["oi"] for r in rs if r.get("oi") is not None]
        out.append({
            "time": start.strftime("%H:%M"), "frames": len(rs),
            "max_gap_s": round(max(gaps), 1) if gaps else None,
            "open": rs[0].get("ltp"), "close": rs[-1].get("ltp"),
            "vol": vol, "delta_est": delta, "delta_ratio": round(delta / vol, 3) if vol else None,
            "book_imb": round(statistics.fmean(books), 3) if books else None,
            "top5_imb": round(statistics.fmean(tops), 3) if tops else None,
            "spread_med": round(statistics.median(spreads), 2) if spreads else None,
            "oi_chg": (ois[-1] - ois[0]) if len(ois) > 1 else None,
        })
    return out


def main(argv):
    day = argv[0]
    table = bars(day)
    folder = ROOT / "data" / "research" / "orderflow"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day}.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(table[0]))
        writer.writeheader()
        writer.writerows(table)
    print(f"{len(table)} bars -> {path}")
    if "--print" in argv:
        for r in table:
            print(r)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
