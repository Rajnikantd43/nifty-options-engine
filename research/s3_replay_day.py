"""Replay one historical day through the LIVE S3 forward tracker and show its emails.

The same `S3ForwardTracker` that runs live is fed cycle by cycle (09:20 .. 15:30,
three seconds after each bar closes) with:
* real NIFTY 5-minute candles (Upstox history, five prior sessions for warm-up);
* an option chain rebuilt from REAL expired-option 5-minute closes. Historical
  bid/ask do not exist, so bid/ask are MODELLED as close -/+ max(0.05, 0.25%):
  replay emails are labelled accordingly. A leg with no print in the last
  10 minutes is absent, never estimated.
Writes only under C:\\NiftyData\\history\\replays\\<day>\\ — never to live data.

    python -m research.s3_replay_day --day 2026-09-03 [--send]
"""

import argparse
import json
import math
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402

REPLAY_NOTE = ("REPLAY of a past day on real NIFTY candles and real option prints; "
               "bid/ask MODELLED (no historical quotes). Not a live result.")


@dataclass
class Inputs:
    closed_candles: list
    option_chain: object
    spot: float
    now: datetime


def chain_for(expiry, day, clock, spot, now):
    from app.market_data.models import OptionChainSnapshot, OptionLeg, OptionStrike, OptionType
    from research.option_sim import half, price_at
    folder = HISTORY_DIR / "options" / expiry
    if not folder.exists():
        return None
    meta = {(c.get("instrument_type"), float(c.get("strike_price", 0))): c
            for c in json.loads((folder / "contracts.json").read_text(encoding="utf-8"))}
    atm = math.floor(spot / 50 + 0.5) * 50
    strikes = []
    for strike in (atm + 50 * k for k in range(-5, 6)):
        legs = {}
        for kind, option_type in (("CE", OptionType.CE), ("PE", OptionType.PE)):
            price = price_at(expiry, kind, int(strike), day, clock)
            info = meta.get((kind, float(strike)))
            legs[kind] = None if price is None or info is None else OptionLeg(
                instrument_key=info["instrument_key"], option_type=option_type,
                last_price=price, bid_price=round(max(price - half(price), 0.05), 2),
                ask_price=round(price + half(price), 2))
        if legs["CE"] or legs["PE"]:
            strikes.append(OptionStrike(float(strike), expiry, call=legs["CE"], put=legs["PE"]))
    return OptionChainSnapshot("NSE_INDEX|Nifty 50", expiry, now, spot, tuple(strikes))


def replay(day_text):
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import StorageConfig, load_settings
    from app.market_data.models import Candle
    from app.storage.csv_store import CsvStore
    from app.strategies import s3_gap_fill as s3
    from app.utils.time_utils import IST

    root = HISTORY_DIR / "replays" / day_text
    if root.exists():
        for path in root.rglob("*"):
            if path.is_file():
                path.unlink()
    settings = replace(load_settings(), storage=StorageConfig(data_dir=str(root)))
    nifty = load_index("NIFTY")
    days = sorted(nifty)
    index = days.index(day_text)
    candles = [Candle("NSE_INDEX|Nifty 50",
                      datetime.fromisoformat(t).astimezone(IST), 5, o, h, l, c, closed=True)
               for d in days[max(0, index - 5):index + 1] for (t, o, h, l, c) in nifty[d]]
    expiries = json.loads((HISTORY_DIR / "options" / "expiries.json").read_text(encoding="utf-8"))
    day = date.fromisoformat(day_text)
    expected = s3.nearest_expiry_from_tomorrow(expiries, day)
    lot = None
    if expected:
        for item in json.loads((HISTORY_DIR / "options" / expected / "contracts.json")
                               .read_text(encoding="utf-8")):
            if item.get("lot_size"):
                lot = int(float(item["lot_size"]))
                break
    emails = []
    tracker = s3.S3ForwardTracker(settings, notify=lambda s, b: emails.append((s, b)))
    store = CsvStore(settings, day)
    store.ensure_ready()
    for bar in [c for c in candles if c.start.date() == day]:
        now = bar.start + timedelta(minutes=5, seconds=3)
        seen = [c for c in candles if c.start <= bar.start]
        chain = chain_for(expected, day_text, bar.start.strftime("%H:%M"), bar.close, now) if expected else None
        tracker.on_cycle(Inputs(seen, chain, bar.close, now), store, lot or settings.risk.lot_size,
                         now, expiries)
    summary = s3.forward_summary(root)
    return emails, summary, store.read(s3.FILE)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", required=True)
    parser.add_argument("--send", action="store_true",
                        help="also email the result to the configured inbox, marked TEST REPLAY")
    args = parser.parse_args()
    emails, summary, rows = replay(args.day)
    print(REPLAY_NOTE)
    print(f"Journal: {[r['status'] for r in rows]}\n")
    for subject, body in emails:
        print(f"SUBJECT: {subject}\n{body}\n")
    print("DAILY SUMMARY SECTION:\n" + summary)
    if args.send:
        from app.alerts.manager import AlertManager
        from app.config.settings import load_settings
        manager = AlertManager(load_settings())
        for subject, body in emails:
            ok = manager.notify(f"[TEST REPLAY {args.day}] {subject}", REPLAY_NOTE + "\n\n" + body)
            print(f"sent: {ok}  {subject}")
        manager.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
