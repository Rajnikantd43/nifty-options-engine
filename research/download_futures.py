"""F2 data collection: expired NIFTY monthly futures, 5-minute candles with volume and OI.

Collection only — no study is run here (docs/STRATEGY_LAB.md: collect first,
register the study, then test). Each contract is stored whole with its metadata
and the retrieval time, so the roll rule can be chosen and registered later
without re-downloading.

Layout under C:\\NiftyData\\history\\futures\\:
    contracts.json                 one entry per contract: expiry, instrument_key,
                                   trading_symbol, lot_size, window, retrieved_at, rows
    NIFTY_FUT_<expiry>.csv         timestamp,open,high,low,close,volume,oi

    python -m research.download_futures
"""

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, NIFTY, Pacer, write_rows  # noqa: E402

FOLDER = HISTORY_DIR / "futures"
# Months are fetched one calendar month per request (the 5-minute range limit).
LEAD_DAYS = 70     # a monthly contract is the near month for ~1 month; keep ~2 more for roll studies


def candidate_expiries(expiries, manifest):
    """Every listed expiry not yet resolved. Futures expiries are DISCOVERED by
    asking `future/contract` for each one, never computed: the expiry list mixes
    weekly and monthly dates and holidays move the monthly one (e.g. Apr 2025
    monthly was the 24th, while the month's last listed expiry was the 30th)."""
    checked = set(manifest.get("_no_future", []))
    return [e for e in sorted(expiries) if e < date.today().isoformat()
            and e not in manifest and e not in checked]


def month_windows(start: date, end: date):
    current = start
    while current <= end:
        nxt = (current.replace(day=1) + timedelta(days=32)).replace(day=1)
        yield current, min(nxt - timedelta(days=1), end)
        current = nxt


def main() -> int:
    from app.broker.upstox import UpstoxClient
    from app.config.settings import load_settings
    pacer = Pacer(UpstoxClient(load_settings()))
    FOLDER.mkdir(parents=True, exist_ok=True)
    expiries = (pacer.get("/expired-instruments/expiries", {"instrument_key": NIFTY}).get("data") or [])
    manifest_path = FOLDER / "contracts.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    for expiry in candidate_expiries(expiries, manifest):
        path = FOLDER / f"NIFTY_FUT_{expiry}.csv"
        data = pacer.get("/expired-instruments/future/contract",
                         {"instrument_key": NIFTY, "expiry_date": expiry}).get("data") or []
        if not data:
            manifest.setdefault("_no_future", []).append(expiry)
            manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
            continue
        contract = data[0]
        key = contract["instrument_key"]
        end = date.fromisoformat(expiry)
        start = end - timedelta(days=LEAD_DAYS)
        rows = {}
        for first, last in month_windows(start, end):
            payload = pacer.get(f"/expired-instruments/historical-candle/{quote(key, safe='')}"
                                f"/5minute/{last.isoformat()}/{first.isoformat()}")
            for c in (payload.get("data") or {}).get("candles") or []:
                rows[c[0]] = (c[0], c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else "")
        ordered = [rows[k] for k in sorted(rows)]
        write_rows(path, ("timestamp", "open", "high", "low", "close", "volume", "oi"), ordered)
        manifest[expiry] = {"instrument_key": key, "trading_symbol": contract.get("trading_symbol"),
                            "lot_size": contract.get("lot_size"), "window": [start.isoformat(), expiry],
                            "retrieved_at": datetime.now().isoformat(timespec="seconds"),
                            "rows": len(ordered),
                            "first": ordered[0][0] if ordered else None,
                            "last": ordered[-1][0] if ordered else None}
        manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        print(f"{expiry}: {contract.get('trading_symbol')} {len(ordered)} bars")
    contracts = {k: v for k, v in manifest.items() if not k.startswith("_")}
    empty = sorted(k for k, v in contracts.items() if not v["rows"])
    print(f"done: {pacer.calls} calls; {len(contracts)} futures contracts on disk; "
          f"empty (coverage gap, recorded not estimated): {empty or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
