"""Quote observability log (research copy, 18 Nov 2026). RECORD ONLY.

Writes <DATA_DIR>/<day>/quote_observations.jsonl for every NSE_FO feed update (options and futures):
bid, ask, LTP, the exchange last-trade time (`ltt`), the LOCAL receive time (`recv`), the gap since
the previous update of the same instrument, whether bid/ask/LTP changed, and the price each existing
rule WOULD use from this update:
  * exit_source  - mirrors runner.py `_check_position` (bid if > 0, else LTP) for paper/live exit valuation;
  * entry_source - mirrors paper_position.entry_fill_price (ask if > 0, else LTP);
  * fresh_by_ltt - mirrors the existing freshness check (0 <= age by last-trade time <= FEED_STALE_SECONDS),
    evaluated at the receive time; `ltt_age_s` shows how old the last trade was when the quote arrived.
Every 60 s a `health` line lists, per instrument, seconds since the last update, plus dropped/failed
counts. Decision-time prices stay in option_chain.csv / signals.csv and real-order prices in
live_orders.jsonl; these lines give the feed side at the same moments.

Safety:
* Never changes a tick, a decision, a freshness check, a risk limit or an order. It only reads ticks.
* `observe()` is O(1) and never raises or blocks: a bounded queue, a daemon writer thread, drops counted.
* Writes only into an EXISTING day folder (the engine creates it); it never creates data/<date>.
* Disabled with environment variable NIFTY_QUOTE_LOG=0.
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

FILE = "quote_observations.jsonl"
HEALTH_FILE = "quote_log_health.jsonl"   # loss counters stay visible when the quote file is capped
HEALTH_BYTES_MAX = 5 * 1024 * 1024
QUEUE_MAX = 20_000
HEALTH_SECONDS = 60.0
DAY_BYTES_MAX = 200 * 1024 * 1024        # per-day file cap
FREE_BYTES_MIN = 2 * 1024 ** 3           # stop writing below 2 GB free (trading persistence first)


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def exit_source(tick) -> tuple[str | None, float | None]:
    """The rule in runner.py `_check_position`: bid when > 0, else LTP."""
    bid, ltp = _num(tick.bid_price), _num(tick.last_price)
    if bid is not None:
        return "bid", bid
    if ltp is not None:
        return "ltp", ltp
    return None, None


def entry_source(tick) -> tuple[str | None, float | None]:
    """The rule in paper_position.entry_fill_price: ask when > 0, else LTP."""
    ask, ltp = _num(tick.ask_price), _num(tick.last_price)
    if ask is not None:
        return "ask", ask
    if ltp is not None:
        return "ltp", ltp
    return None, None


def record(tick, previous, stale_seconds: float) -> dict[str, Any]:
    """One observation line. Missing timestamps stay null, never invented.
    `ltt` is the exchange last-trade time as sent (null when absent; Codex: the normaliser's
    receive-time fallback is never reported as a trade). `fresh_as_engine` applies the engine's
    existing check to the timestamp the engine actually uses (which may be that fallback)."""
    recv, ltt, engine_time = tick.received_at, getattr(tick, "exchange_ltt", None), tick.timestamp
    ltt_age = (recv - ltt).total_seconds() if (recv is not None and ltt is not None) else None
    engine_age = (recv - engine_time).total_seconds() if (recv is not None and engine_time is not None) else None
    since = None
    if previous is not None and recv is not None and previous.received_at is not None:
        since = (recv - previous.received_at).total_seconds()
    unchanged = None
    if previous is not None:
        unchanged = (previous.bid_price, previous.ask_price, previous.last_price) == \
                    (tick.bid_price, tick.ask_price, tick.last_price)
    xs, xp = exit_source(tick)
    es, ep = entry_source(tick)
    return {"kind": "tick", "instrument": tick.instrument_key,
            "recv": recv.isoformat(timespec="milliseconds") if recv else None,
            "ltt": ltt.isoformat(timespec="milliseconds") if ltt else None,
            "ltt_age_s": round(ltt_age, 3) if ltt_age is not None else None,
            "since_prev_s": round(since, 3) if since is not None else None,
            "unchanged": unchanged,
            "bid": tick.bid_price, "ask": tick.ask_price, "ltp": tick.last_price,
            "bid_qty": tick.bid_qty, "ask_qty": tick.ask_qty,
            "exit_source": xs, "exit_price": xp, "entry_source": es, "entry_price": ep,
            "ltt_missing": ltt is None,
            "fresh_by_ltt": (0 <= ltt_age <= stale_seconds) if ltt_age is not None else None,
            "fresh_as_engine": (0 <= engine_age <= stale_seconds) if engine_age is not None else None}


class QuoteLog:
    def __init__(self, data_dir: Path | None, stale_seconds: float = 20.0, enabled: bool = True,
                 clock=time.monotonic):
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.stale_seconds = stale_seconds
        self.enabled = bool(enabled and self.data_dir is not None)
        self.clock = clock
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self.dropped = 0
        self.failed = 0
        self.no_folder = 0
        self.capped = 0
        self._previous: dict[str, Any] = {}
        self._last_recv: dict[str, datetime] = {}
        self._last_health = clock()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._retry_after = float("-inf")
        self._write_lock = threading.RLock()

    @classmethod
    def from_settings(cls, settings) -> "QuoteLog":
        try:
            data_dir = settings.storage.data_path()
            stale = float(settings.feed.stale_seconds)
        except Exception:
            return cls(None, enabled=False)
        # Off under pytest unless a test turns it on explicitly, so test ticks can never land in a
        # real data folder (post-deploy test runs execute inside the live tree).
        switch = os.environ.get("NIFTY_QUOTE_LOG")
        enabled = switch == "1" or (switch is None and "PYTEST_CURRENT_TEST" not in os.environ)
        return cls(data_dir, stale, enabled=enabled)

    def observe(self, tick) -> None:
        """Never raises, never blocks."""
        if not self.enabled:
            return
        try:
            if not str(tick.instrument_key).startswith("NSE_FO|"):
                return
            line = record(tick, self._previous.get(tick.instrument_key), self.stale_seconds)
            self._previous[tick.instrument_key] = tick
            if tick.received_at is not None:
                self._last_recv[tick.instrument_key] = tick.received_at
            day = (tick.received_at or tick.timestamp).date().isoformat()
        except Exception:
            self.failed += 1
            return
        try:
            # Codex round 2: the writer start is retried independently of the enqueue, so a queue
            # that filled during failed starts can never keep the writer offline.
            self._ensure_thread()
        except Exception:
            self.failed += 1
        try:
            self.queue.put_nowait((day, line))
        except queue.Full:
            self.dropped += 1
        except Exception:
            self.failed += 1

    def health(self, now: datetime) -> dict[str, Any]:
        try:
            snapshot = dict(self._last_recv)                  # feed thread may be writing
        except RuntimeError:
            snapshot = {}
        ages = {k: round((now - v).total_seconds(), 3) for k, v in snapshot.items()}
        return {"kind": "health", "at": now.isoformat(timespec="milliseconds"),
                "seconds_since_update": ages, "dropped": self.dropped, "failed": self.failed,
                "no_folder": self.no_folder, "capped": self.capped, "queued": self.queue.qsize()}

    def health_due(self, now: datetime) -> None:
        """Codex: health comes from the WRITER on a timer, so a complete feed stall still shows
        growing silence ages (the observe path is silent when no tick arrives)."""
        if self.clock() - self._last_health < HEALTH_SECONDS:
            return
        self._last_health = self.clock()
        try:
            self.queue.put_nowait((now.date().isoformat(), self.health(now)))
        except queue.Full:
            self.dropped += 1

    def _ensure_thread(self) -> None:
        if self._thread is not None:
            return
        with self._start_lock:
            if self._thread is None:
                if self.clock() < self._retry_after:
                    return                                # back off after a failed start
                thread = threading.Thread(target=self._run, name="quote-log", daemon=True)
                try:
                    thread.start()                        # Codex: published only after start succeeds
                except Exception:
                    self._retry_after = self.clock() + 5.0
                    raise
                self._thread = thread
                atexit.register(self.flush_at_exit)

    def flush_at_exit(self, budget_seconds: float = 2.0) -> int:
        """Codex round 2: on a normal process exit, write what is still queued (bounded time);
        the count left unwritten is reported in the last health line."""
        # Codex final review: one writer at a time. The lock is held by drain() for dequeue AND write,
        # so this waits for a batch the daemon already took, then writes the rest in order.
        # Gate review (18 Nov): the disk I/O runs on a helper daemon thread and the exit thread waits
        # at most `budget_seconds`, so a stalled disk can never hold the process open at shutdown.
        result = {"written": 0}

        def flush() -> None:
            deadline = time.monotonic() + budget_seconds
            if not self._write_lock.acquire(timeout=budget_seconds):
                return
            try:
                while time.monotonic() < deadline:
                    n = self.drain(5_000)
                    result["written"] += n
                    if n == 0:
                        break
            finally:
                self._write_lock.release()
        helper = threading.Thread(target=flush, name="quote-log-exit", daemon=True)
        try:
            helper.start()          # Python >= 3.12 refuses threads at exit: then skip, never block
        except RuntimeError:
            return 0
        helper.join(budget_seconds)
        return result["written"]

    def drain(self, limit: int | None = None) -> int:
        """Write queued lines (the writer thread's body; also used by tests). Holds the write lock
        from dequeue to write, so no other drain can interleave or overtake a batch in flight."""
        with self._write_lock:
            return self._drain(limit)

    def _drain(self, limit: int | None) -> int:
        written = 0
        batches: dict[str, list[str]] = {}
        while limit is None or written < limit:
            try:
                day, line = self.queue.get_nowait()
            except queue.Empty:
                break
            # Release gate: health lines go to their own file with their own small cap, so a full
            # quote file can never hide the counters that report the loss.
            name, cap = (HEALTH_FILE, HEALTH_BYTES_MAX) if line.get("kind") == "health" else (FILE, DAY_BYTES_MAX)
            batches.setdefault((day, name, cap), []).append(json.dumps(line, separators=(",", ":")))
            written += 1
        for (day, name, cap), lines in batches.items():
            try:                                          # Codex: one day's I/O error never loses the others
                folder = self.data_dir / day
                if not folder.is_dir():
                    self.no_folder += len(lines)          # never creates data/<date>
                    continue
                # Codex round 3: never compete with trading persistence for disk space.
                target = folder / name
                size = target.stat().st_size if target.exists() else 0
                payload = ("\n".join(lines) + "\n").encode("utf-8")
                if size:
                    # Codex final review: a previous append cut short (disk error) leaves no newline;
                    # start on a fresh line so the partial record never merges with the next one.
                    with open(target, "rb") as tail:
                        tail.seek(-1, os.SEEK_END)
                        if tail.read(1) != b"\n":
                            payload = b"\n" + payload
                # Codex final review: the pending append (including any fresh-line byte) counts
                # against both limits.
                if (size + len(payload) > cap
                        or shutil.disk_usage(folder).free - len(payload) < FREE_BYTES_MIN):
                    self.capped += len(lines)
                    continue
                with open(target, "ab") as handle:
                    handle.write(payload)
            except OSError:
                self.failed += len(lines)
        return written

    def _run(self) -> None:
        from app.utils.time_utils import now_ist
        while True:
            try:
                self.health_due(now_ist())
                if self.drain(5_000) == 0:
                    time.sleep(0.5)
            except Exception:
                self.failed += 1
                time.sleep(1.0)
