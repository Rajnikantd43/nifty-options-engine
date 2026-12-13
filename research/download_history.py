"""Download NIFTY, India VIX and expired NIFTY option history from Upstox.

Read-only market data. Resumable: every file that already exists is skipped,
so an interrupted run continues where it stopped. Paced at about one request
per second to stay inside Upstox's 2,000-requests-per-30-minutes limit; a rate
limit response waits a full minute before retrying.

Layout under HISTORY_DIR (default C:\\NiftyData\\history):

    index/NIFTY_5m_YYYY-MM.csv           timestamp,open,high,low,close
    index/VIX_5m_YYYY-MM.csv
    options/expiries.json
    options/<expiry>/contracts.json      the broker's contract list
    options/<expiry>/<CE|PE>_<strike>.csv timestamp,open,high,low,close,volume,oi

Option prices are real traded 5-minute candles of the expired contracts. Nothing
is interpolated; a contract with no candles is written with a header only.

    python -m research.download_history [--from 2022-01] [--only index|options]
"""

import argparse
import csv
import io
import json
import logging
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.broker.upstox import BASE_URL, BrokerAuthError, BrokerError, UpstoxClient  # noqa: E402
from app.config.settings import load_settings  # noqa: E402
from app.utils.evidence_guard import (  # noqa: E402
    EvidenceCollision, append_line, is_append_only, sha256_bytes, sha256_file, write_once)

HISTORY_DIR = Path(os.environ.get("HISTORY_DIR", r"C:\NiftyData\history"))
NIFTY = "NSE_INDEX|Nifty 50"
PACE_SECONDS = 0.95
STRIKE_MARGIN_POINTS = 300      # beyond the week's NIFTY range, each side
LOG = logging.getLogger("history")


class Pacer:
    def __init__(self, client: UpstoxClient):
        self.client = client
        self.calls = 0
        self._last = 0.0

    def get(self, path: str, params=None, base: str = BASE_URL) -> dict:
        for attempt in range(6):
            wait = PACE_SECONDS - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            try:
                return self.client._market_get(path, base=base, params=params)
            except BrokerAuthError:
                raise
            except BrokerError as error:
                if "rate limit" in str(error) and attempt < 5:
                    LOG.warning("rate limited; sleeping 60s")
                    time.sleep(60)
                    continue
                raise
        raise BrokerError("gave up after repeated rate limits")


def months(start: date, end: date):
    current = date(start.year, start.month, 1)
    while current <= end:
        following = date(current.year + current.month // 12, current.month % 12 + 1, 1)
        yield current, min(following - timedelta(days=1), end)
        current = following


def csv_bytes(header, rows) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def write_rows(path: Path, header, rows) -> None:
    """Create a history file. Never replaces an existing one (CM10): identical bytes are a
    no-op, different bytes raise EvidenceCollision and leave the file untouched."""
    write_once(path, csv_bytes(header, rows))


INDEX_HEADER = ("timestamp", "open", "high", "low", "close")


def _read_index_rows(path: Path) -> list[tuple]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return [tuple(r) for r in reader]


def stage_index(name: str, month: str, rows, fetched_at: datetime) -> Path:
    """Write a downloaded month as an immutable, timestamped staging artifact."""
    stamp = fetched_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    data = csv_bytes(INDEX_HEADER, rows)
    path = HISTORY_DIR / "staging" / "index" / f"{name}_5m_{month}__{stamp}__{sha256_bytes(data)[:12]}.csv"
    write_once(path, data)
    return path


def staged_index_files(name: str, month: str, history_dir: Path | None = None) -> list[Path]:
    """Staged downloads of one month, newest first."""
    folder = Path(history_dir or HISTORY_DIR) / "staging" / "index"
    return sorted(folder.glob(f"{name}_5m_{month}__*.csv"), reverse=True) if folder.exists() else []


def publish_append_only(path: Path, rows, publisher: str) -> str:
    """Extend a canonical month file only if every existing row is unchanged and new rows
    are strictly later. The previous bytes are kept as a versioned artifact and the
    publication is journalled. Returns PUBLISHED, UNCHANGED or REFUSED_REVISION."""
    rows = [tuple(str(x) for x in r) for r in rows]
    old = _read_index_rows(path)
    if rows == old:
        return "UNCHANGED"
    ledger = HISTORY_DIR / "publications.jsonl"
    entry = {"path": str(path.relative_to(HISTORY_DIR)).replace("\\", "/"), "publisher": publisher,
             "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "old_sha256": sha256_file(path), "old_rows": len(old), "new_rows": len(rows)}
    if not is_append_only(old, rows):
        append_line(ledger, dict(entry, result="REFUSED_REVISION"))
        return "REFUSED_REVISION"
    version = HISTORY_DIR / "versions" / "index" / f"{path.stem}.{entry['old_sha256'][:16]}.csv"
    write_once(version, path.read_bytes())
    data = csv_bytes(INDEX_HEADER, rows)
    temporary = path.with_name(f".{path.name}.publish.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)                   # atomic; old bytes already versioned
    append_line(ledger, dict(entry, result="PUBLISHED", new_sha256=sha256_bytes(data),
                             version=str(version.relative_to(HISTORY_DIR)).replace("\\", "/")))
    return "PUBLISHED"


def download_index(pacer: Pacer, key: str, name: str, start: date, end: date, publish: bool = False) -> None:
    """Completed months already stored are final and skipped. A month with no file is
    created. A month whose file exists is NEVER replaced by default: the download is
    staged as an immutable artifact (history/staging/index). `publish` (owner-run only)
    extends the canonical file when the change is strictly append-only."""
    folder = HISTORY_DIR / "index"
    folder.mkdir(parents=True, exist_ok=True)
    for first, last in months(start, end):
        path = folder / f"{name}_5m_{first:%Y-%m}.csv"
        if path.exists() and last < end - timedelta(days=1):
            continue
        rows = pacer.client.historical_candles(key, "minutes", 5, last, first)
        pacer.calls += 1
        time.sleep(PACE_SECONDS)
        rows = sorted((r[0], r[1], r[2], r[3], r[4]) for r in rows)
        month = f"{first:%Y-%m}"
        staged = stage_index(name, month, rows, datetime.now(timezone.utc))
        if not path.exists():
            write_rows(path, INDEX_HEADER, rows)
            outcome = "CREATED"
        elif publish:
            outcome = publish_append_only(path, rows, "download_history --publish-append-only")
        else:
            outcome = "STAGED_ONLY (canonical file unchanged)"
        LOG.info("%s %s: %d bars; staged %s; %s", name, month, len(rows), staged.name, outcome)


SESSION_FIRST_BAR = "09:15"
SESSION_LAST_BAR = "15:25"


def in_session(timestamp: str) -> bool:
    """Regular-session 5-minute bar (start 09:15 .. 15:25).

    The broker returns an extra post-close 15:30 bar on some days (92 sessions,
    mostly 2022). It is not tradeable, and using it as the day's close shifted
    prior-close and prior-VIX values; Codex's review traced 11 S1 differences to it.
    """
    return SESSION_FIRST_BAR <= timestamp[11:16] <= SESSION_LAST_BAR


def load_index(name: str) -> dict[str, list[tuple]]:
    """date -> [(timestamp, o, h, l, c)], regular-session bars only."""
    by_day: dict[str, list[tuple]] = {}
    for path in sorted((HISTORY_DIR / "index").glob(f"{name}_5m_*.csv")):
        with open(path, encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if not in_session(row["timestamp"]):
                    continue
                by_day.setdefault(row["timestamp"][:10], []).append(
                    (row["timestamp"], float(row["open"]), float(row["high"]),
                     float(row["low"]), float(row["close"])))
    return by_day


def download_options(pacer: Pacer) -> None:
    root = HISTORY_DIR / "options"
    root.mkdir(parents=True, exist_ok=True)
    expiries_path = root / "expiries.json"
    payload = pacer.get("/expired-instruments/expiries", {"instrument_key": NIFTY})
    expiries = sorted(payload.get("data") or [])
    if expiries_path.exists():
        # CM10: research reads this list; it may only grow. The old bytes are versioned.
        old = json.loads(expiries_path.read_text(encoding="utf-8"))
        if expiries != old:
            if not set(old) <= set(expiries):
                raise EvidenceCollision("expiries.json: provider list drops stored expiries; not replaced")
            data = expiries_path.read_bytes()
            write_once(HISTORY_DIR / "versions" / "options" / f"expiries.{sha256_bytes(data)[:16]}.json", data)
            temporary = expiries_path.with_name(".expiries.json.tmp")
            temporary.write_text(json.dumps(expiries), encoding="utf-8")
            os.replace(temporary, expiries_path)
    else:
        write_once(expiries_path, json.dumps(expiries).encode("utf-8"))
    LOG.info("%d expired NIFTY expiries", len(expiries))

    nifty = load_index("NIFTY")
    for index, expiry in enumerate(expiries):
        folder = root / expiry
        folder.mkdir(exist_ok=True)
        done = folder / ".complete"
        if done.exists():
            continue
        contracts_path = folder / "contracts.json"
        if contracts_path.exists():
            contracts = json.loads(contracts_path.read_text(encoding="utf-8"))
        else:
            data = pacer.get("/expired-instruments/option/contract",
                             {"instrument_key": NIFTY, "expiry_date": expiry})
            contracts = data.get("data") or []
            contracts_path.write_text(json.dumps(contracts), encoding="utf-8")

        expiry_day = date.fromisoformat(expiry)
        previous = (date.fromisoformat(expiries[index - 1]) if index
                    else expiry_day - timedelta(days=7))
        # From a few days before the contract becomes the traded weekly (so the
        # previous session's OI exists) to its expiry.
        start = previous - timedelta(days=4)
        days = [d for d in nifty if start.isoformat() <= d <= expiry]
        if not days:
            LOG.warning("%s: no NIFTY bars for the window; skipped", expiry)
            continue
        low = min(bar[3] for d in days for bar in nifty[d])
        high = max(bar[2] for d in days for bar in nifty[d])
        lo, hi = low - STRIKE_MARGIN_POINTS, high + STRIKE_MARGIN_POINTS
        wanted = [c for c in contracts
                  if lo <= float(c.get("strike_price", 0)) <= hi
                  and c.get("instrument_type") in ("CE", "PE")]
        for contract in wanted:
            strike = float(contract["strike_price"])
            path = folder / f"{contract['instrument_type']}_{strike:.0f}.csv"
            if path.exists():
                continue
            key = contract["instrument_key"]
            data = pacer.get(f"/expired-instruments/historical-candle/{quote(key, safe='')}"
                             f"/5minute/{expiry}/{start.isoformat()}")
            candles = (data.get("data") or {}).get("candles") or []
            rows = sorted((c[0], c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else "")
                          for c in candles)
            write_rows(path, ("timestamp", "open", "high", "low", "close", "volume", "oi"), rows)
        done.write_text(f"{len(wanted)} contracts", encoding="utf-8")
        LOG.info("[%d/%d] %s: %d contracts, strikes %.0f-%.0f, %d calls so far",
                 index + 1, len(expiries), expiry, len(wanted), lo, hi, pacer.calls)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="start", default="2022-01")
    parser.add_argument("--only", choices=("index", "options"))
    parser.add_argument("--publish-append-only", action="store_true",
                        help="owner-run: extend existing month files when strictly append-only")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(HISTORY_DIR / "download.log",
                                                      encoding="utf-8")])
    for noisy in ("urllib3", "app"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    settings = load_settings()
    pacer = Pacer(UpstoxClient(settings))
    start = date.fromisoformat(args.start + "-01")
    end = date.today()
    try:
        if args.only in (None, "index"):
            download_index(pacer, NIFTY, "NIFTY", start, end, args.publish_append_only)
            download_index(pacer, settings.instruments.vix_key, "VIX", start, end, args.publish_append_only)
        if args.only in (None, "options"):
            download_options(pacer)
    except BrokerAuthError:
        LOG.error("Upstox token expired or invalid; run `python main.py login` and rerun")
        return 2
    except EvidenceCollision as error:
        LOG.error("REFUSED, protected file not replaced: %s", error)
        return 4
    LOG.info("done: %d API calls", pacer.calls)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
