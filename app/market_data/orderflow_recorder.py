"""F3 order-flow recorder: NIFTY front-month futures ticks with 5-level depth.

Research data only. Nothing here feeds the trading engine, signals or risk.

Why: F1/F2 showed price/volume bars carry no edge beyond option costs; the one
untested information is tick-level order flow (aggressor side, delta, CVD,
depth imbalance, absorption). It does not exist in any historical data we have,
so it must be recorded.

Safety:
* Runs on the existing feed connection (no second websocket).
* The feed thread only extracts a small dict and does a non-blocking put on a
  bounded queue; a separate daemon thread writes. A full queue drops records
  (counted) rather than slowing the feed.
* Any writer error disables the recorder for the session (counted, reported in
  the heartbeat); it never raises into the feed or the trading loop.
* Creating data/ORDERFLOW_OFF before the session starts disables recording.
* Files: C:\\NiftyData\\ticks\\<YYYY-MM-DD>\\<instrument>.jsonl (outside OneDrive),
  one JSON object per frame, append-only, flushed every batch.
"""

import gzip
import json
import queue
import threading
from datetime import datetime, timedelta
from pathlib import Path

TICK_ROOT = Path(r"C:\NiftyData\ticks")
STORED_MASTER = Path(r"C:\NiftyData\intel\_masters\NSE.json.gz")
MASTER_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
MASTER_MAX_AGE = timedelta(hours=36)
ROLL_DAYS = 3                        # same roll rule as feature study F2
QUEUE_MAX = 50_000
OFF_FILE = "ORDERFLOW_OFF"


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _load_master(now):
    """NSE instrument rows: the intel collector's stored copy if fresh, else the public file."""
    meta = STORED_MASTER.with_name("NSE.meta.json")
    try:
        if STORED_MASTER.exists() and meta.exists():
            fetched = datetime.fromisoformat(json.loads(meta.read_text(encoding="utf-8"))["fetched_at"])
            if now - fetched <= MASTER_MAX_AGE:
                return json.loads(gzip.decompress(STORED_MASTER.read_bytes())), "stored"
    except (OSError, ValueError, KeyError):
        pass
    import requests
    response = requests.get(MASTER_URL, timeout=(5, 30))
    response.raise_for_status()
    return json.loads(gzip.decompress(response.content)), "downloaded"


def front_month_future(rows, now):
    """Nearest NIFTY index future expiring at least ROLL_DAYS after today."""
    from app.utils.time_utils import IST
    cutoff = now.date() + timedelta(days=ROLL_DAYS)
    futures = []
    for r in rows:
        if (isinstance(r, dict) and r.get("segment") == "NSE_FO" and r.get("instrument_type") == "FUT"
                and r.get("underlying_symbol") == "NIFTY" and isinstance(r.get("expiry"), (int, float))):
            expiry = datetime.fromtimestamp(r["expiry"] / 1000, IST).date()
            if expiry >= cutoff:
                futures.append((expiry, r))
    if not futures:
        return None
    expiry, row = min(futures, key=lambda item: item[0])
    return {"instrument_key": row["instrument_key"], "trading_symbol": row.get("trading_symbol"),
            "expiry": expiry.isoformat(), "lot_size": row.get("lot_size")}


def record_from_feed(received_at, feed):
    """Compact order-flow record from one decoded full-mode futures feed, or None."""
    full = feed.get("fullFeed") if isinstance(feed, dict) else None
    market = full.get("marketFF") if isinstance(full, dict) else None
    if not isinstance(market, dict):
        return None
    ltpc = market.get("ltpc") if isinstance(market.get("ltpc"), dict) else {}
    quotes = (market.get("marketLevel") or {}).get("bidAskQuote") if isinstance(market.get("marketLevel"), dict) else None
    depth = [[_num(q.get("bidQ")), _num(q.get("bidP")), _num(q.get("askQ")), _num(q.get("askP"))]
             for q in (quotes or []) if isinstance(q, dict)]
    return {"recv": received_at.isoformat(timespec="milliseconds"), "ltt": _num(ltpc.get("ltt")),
            "ltp": _num(ltpc.get("ltp")), "ltq": _num(ltpc.get("ltq")), "vtt": _num(market.get("vtt")),
            "oi": _num(market.get("oi")), "atp": _num(market.get("atp")), "tbq": _num(market.get("tbq")),
            "tsq": _num(market.get("tsq")), "depth": depth}


class OrderFlowRecorder:
    def __init__(self, instrument_key, root=TICK_ROOT, day=None):
        self.instrument_key = instrument_key
        self.root = Path(root)
        self.day = day
        self._queue = queue.Queue(maxsize=QUEUE_MAX)
        self._stop = threading.Event()
        self._thread = None
        self.enabled = True
        self.stats = {"queued": 0, "written": 0, "dropped": 0, "errors": 0, "last_error": None,
                      "last_record_at": None}

    # Called on the FEED THREAD: must be cheap and must never raise.
    def on_frame(self, received_at, response):
        if not self.enabled:
            return
        try:
            feed = (response.get("feeds") or {}).get(self.instrument_key)
            if feed is None:
                return
            record = record_from_feed(received_at, feed)
            if record is None:
                return
            self._queue.put_nowait(record)
            self.stats["queued"] += 1
        except queue.Full:
            self.stats["dropped"] += 1
        except Exception as error:               # never disturb the feed
            self.stats["errors"] += 1
            self.stats["last_error"] = type(error).__name__

    def start(self):
        self._thread = threading.Thread(target=self._writer, name="orderflow-writer", daemon=True)
        self._thread.start()

    def _path(self, record):
        day = self.day or record["recv"][:10]
        folder = self.root / day
        folder.mkdir(parents=True, exist_ok=True)
        return folder / (self.instrument_key.replace("|", "_") + ".jsonl")

    def _writer(self):
        while not self._stop.is_set() or not self._queue.empty():
            batch = []
            try:
                batch.append(self._queue.get(timeout=0.5))
                while len(batch) < 500:
                    batch.append(self._queue.get_nowait())
            except queue.Empty:
                pass
            if not batch:
                continue
            try:
                with open(self._path(batch[0]), "a", encoding="utf-8") as handle:
                    for record in batch:
                        handle.write(json.dumps(record, separators=(",", ":")) + "\n")
                self.stats["written"] += len(batch)
                self.stats["last_record_at"] = batch[-1]["recv"]
            except Exception as error:
                # Disk problem: stop recording for the session; trading is unaffected.
                self.stats["errors"] += 1
                self.stats["last_error"] = type(error).__name__
                self.enabled = False
                return

    def close(self, timeout=2.0):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        return not (self._thread is not None and self._thread.is_alive())

    def status(self):
        return dict(self.stats, enabled=self.enabled, instrument_key=self.instrument_key,
                    queue_depth=self._queue.qsize())


def build(settings, now):
    """Recorder for today's front-month future, or (None, reason). Never raises."""
    try:
        if (settings.storage.data_path() / OFF_FILE).exists():
            return None, "disabled by ORDERFLOW_OFF"
        rows, source = _load_master(now)
        contract = front_month_future(rows, now)
        if contract is None:
            return None, "no NIFTY future found in the instrument master"
        recorder = OrderFlowRecorder(contract["instrument_key"])
        recorder.contract = dict(contract, master=source)
        recorder.start()
        return recorder, None
    except Exception as error:
        return None, f"recorder unavailable ({type(error).__name__})"
