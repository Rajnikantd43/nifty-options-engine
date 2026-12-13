"""Targeted append-only download of the option strikes round 9 needs (29 Oct 2026).

The frozen downloader (research.download_history) fetched strikes within 300 points
of each week's NIFTY range and marked the expiry complete; R9-IC-EXP's wings sit
further out. This fetches ONLY the missing leg contracts of the registered round-9
entries, through the same paced client and write-once writer: an existing file is
never touched, `.complete` markers and contracts.json are only read.

    python -m research.download_wings [--dry-run]
"""

import json
import logging
import math
import sys
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.broker.upstox import BrokerAuthError, UpstoxClient  # noqa: E402
from app.config.settings import load_settings  # noqa: E402
from app.utils.evidence_guard import EvidenceCollision  # noqa: E402
from research import vrp_study as r9  # noqa: E402
from research.download_history import HISTORY_DIR, Pacer, write_rows  # noqa: E402
from research.option_sim import OOS_END, IS_START, expiries  # noqa: E402

LOG = logging.getLogger("wings")
HEADER = ("timestamp", "open", "high", "low", "close", "volume", "oi")


def needed():
    """(expiry, kind, strike) of every registered round-9 leg whose file is missing."""
    nifty, vix, _ = r9.index()
    missing = set()
    for variant in ("R9-IC-EXP", "R9-IC-EXP-HALF"):
        for day, expiry in r9.entry_days(variant, (IS_START, OOS_END)):
            spot, vx = r9.bar_close(nifty[day], r9.ENTRY_CLOCK), r9.bar_close(vix.get(day, []), r9.ENTRY_CLOCK)
            if spot is None or vx is None:
                continue
            cal = (date.fromisoformat(expiry) - date.fromisoformat(day)).days
            for kind, strike, _ in r9.legs_for(variant, spot, spot * vx / 100 * math.sqrt(cal / 365)):
                if not (HISTORY_DIR / "options" / expiry / f"{kind}_{strike}.csv").exists():
                    missing.add((expiry, kind, strike))
    return sorted(missing)


def window_start(expiry):
    """Same candle window as the frozen downloader: 4 days before the previous expiry."""
    ordered = expiries()
    i = ordered.index(expiry)
    previous = date.fromisoformat(ordered[i - 1]) if i else date.fromisoformat(expiry) - timedelta(days=7)
    return previous - timedelta(days=4)


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    for noisy in ("urllib3", "app"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    todo = needed()
    LOG.info("%d missing leg contracts across %d expiries", len(todo), len({e for e, _, _ in todo}))
    if "--dry-run" in argv:
        return 0
    pacer = Pacer(UpstoxClient(load_settings()))
    contracts, fetched, absent = {}, 0, 0
    try:
        for expiry, kind, strike in todo:
            if expiry not in contracts:
                path = HISTORY_DIR / "options" / expiry / "contracts.json"
                contracts[expiry] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            match = next((c for c in contracts[expiry] if c.get("instrument_type") == kind
                          and float(c.get("strike_price", 0)) == strike), None)
            if match is None:
                absent += 1                              # strike was never listed: nothing to fetch
                continue
            key = quote(match["instrument_key"], safe="")
            data = pacer.get(f"/expired-instruments/historical-candle/{key}/5minute/{expiry}/"
                             f"{window_start(expiry).isoformat()}")
            candles = (data.get("data") or {}).get("candles") or []
            rows = sorted((c[0], c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else "") for c in candles)
            write_rows(HISTORY_DIR / "options" / expiry / f"{kind}_{strike}.csv", HEADER, rows)
            fetched += 1
            if fetched % 25 == 0:
                LOG.info("%d fetched, %d not listed, %d calls", fetched, absent, pacer.calls)
    except BrokerAuthError:
        LOG.error("Upstox token expired or invalid; renew it and rerun (resumable)")
        return 2
    except EvidenceCollision as error:
        LOG.error("REFUSED, protected file not replaced: %s", error)
        return 4
    LOG.info("done: %d fetched, %d strikes not listed by the broker, %d API calls", fetched, absent, pacer.calls)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
