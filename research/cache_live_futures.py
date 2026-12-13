"""Cache the current front-month NIFTY future's 5m candles (with volume/OI) for research.

    python -m research.cache_live_futures NSE_FO|48704 2026-10-27 2026-09-14 2026-10-12

Read-only: one historical-candle request (<= ~1 month) plus one intraday request.
Writes C:\\NiftyData\\history\\futures_live\\<key>_5m.csv (merged, de-duplicated by timestamp).
"""

import csv
import logging
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OUT = Path(r"C:\NiftyData\history\futures_live")


def main(argv):
    logging.disable(logging.CRITICAL)
    from app.broker.upstox import UpstoxClient
    from app.config.settings import load_settings
    key, expiry, start, end = argv
    client = UpstoxClient(load_settings())
    try:
        rows = client.historical_candles(key, "minutes", 5, date.fromisoformat(end), date.fromisoformat(start))
        rows += client.intraday_candles(key, "minutes", 5)
    finally:
        client.session.close()
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{key.replace('|', '_')}_5m.csv"
    merged = {}
    if path.exists():
        with open(path, newline="", encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                merged[r["timestamp"]] = r
    for r in rows:
        merged[r[0]] = {"timestamp": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4],
                        "volume": r[5], "oi": r[6] if len(r) > 6 else "", "expiry": expiry}
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["timestamp", "open", "high", "low", "close", "volume", "oi", "expiry"])
        writer.writeheader()
        for stamp in sorted(merged):
            writer.writerow(merged[stamp])
    print(f"{len(merged)} bars -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
