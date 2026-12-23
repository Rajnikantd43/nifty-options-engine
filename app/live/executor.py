"""Live executor: real Upstox orders that follow the paper engine (PAPER_MODE=false).

The paper engine stays the source of every decision. This layer only mirrors:

  paper ENTRY    -> BUY LIMIT at the ask (min of paper lots and LIVE_MAX_LOTS,
                    shrunk to fit the balance and the remaining day-loss budget)
                    12 Nov 2026: priced at a fresh live ask, never above the signal's
                    ask + LIVE_ENTRY_MAX_SLIPPAGE_PERCENT. 13 Nov (rc-.41): repriced
                    (broker MODIFY, up to twice, within that cap) ONLY when
                    LIVE_ENTRY_REPRICE_ENABLED=true; off by default, an unfilled entry
                    simply waits LIVE_ENTRY_TIMEOUT_SECONDS and is cancelled
  entry filled   -> SELL SL (stop-limit) at the paper stop premium, held by the
                    exchange so a crash or lost network cannot leave it unprotected
  paper EXIT     -> cancel the stop, SELL LIMIT just under the bid; repriced once,
                    then the owner is alerted if it still has not filled
  paper PARTIAL  -> the same, for whole lots only, with a new stop for the rest

8 Nov 2026 (audit U1/U2/U4): an exit is a saved INTENT, worked on every poll
until the broker shows it done; one failed request never ends it. The broker
holding is read before the stop is touched (broker unreachable = the stop stays),
a sell whose outcome is unknown is looked up by its tag before anything is sent
again, no sell is ever larger than the broker holding, and between retries the
exchange stop is put back. A live position whose paper position is gone (lost
exit, restart without the paper position) and a session that stops or cannot
start with one open are closed by the engine itself.

Real-account rules (owner, 7 Nov 2026), checked on every poll with the live
premium: day P&L <= -LIVE_DAY_LOSS_LIMIT or >= LIVE_DAY_PROFIT_LOCK closes the
live position and stops new live entries for the day. LIVE_MAX_TRADES_PER_DAY
caps entries; a BUY that filled nothing does not count as one (12 Nov), but
attempts are capped one above it. A `LIVE_STOP` file stops new entries at once.
Before every new real BUY (13 Nov) the broker's positions and working orders are
read fresh: any position, or any order still working, that is not an open engine
trade (manual, unowned, or the engine's own not yet confirmed finished) skips the
entry, as does an unreadable or slow read. Nothing is ever cancelled for it.

Anything uncertain (broker timeout, unknown fill, an exit that will not fill,
a broker position that does not match the record) HALTS new entries and emails
the owner. Halts never block an exit. Paper trading, learning and research see
none of this: their inputs and outputs are unchanged.

DRY RUN (PAPER_MODE=true, owner 7 Nov 2026): the same executor runs against
`DryRunOrders`. The real read-only checks happen (static IP, available funds,
broker positions, through ORDER_PROXY_URL), every order the mirror WOULD send is
written to `live_orders_dry.jsonl`, and fills are simulated from live premiums.
Nothing is sent to the exchange and nothing is emailed. PAPER_MODE stays the
only switch: false = real orders.
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from app.config.settings import PROJECT_ROOT, Settings
from app.live import preopen
from app.live.orders import (CANCELLED, COMPLETE, REJECTED, OrderError, OrderStatus,
                             OrderUncertain, UpstoxOrderClient)
from app.positions.charges import BUY, SELL, order_charges
from app.utils.logging import get_logger
from app.utils.time_utils import now_ist

LOGGER = get_logger("live.executor")
# rc-.42: tracked-file hashes of the code this process loaded (see LiveExecutor.gate_running_code).
_CODE_AT_IMPORT = preopen.file_hashes(PROJECT_ROOT)

TICK = 0.05
PENDING_ENTRY, OPEN, CLOSED, NOT_FILLED = "PENDING_ENTRY", "OPEN", "CLOSED", "NOT_FILLED"
POLL_INTERVAL_SECONDS = 2.0
# A paper entry not acted on within this time is not chased at a stale price.
ENTRY_MAX_DELAY_SECONDS = 30.0
# 12 Nov 2026: a 09:40 BUY at a 6 s old ask went unfilled in a breakout. An unfilled
# entry is moved up to the fresh ask (within its cap) after this long, at most
# ENTRY_MAX_REPRICES times; each reprice extends the entry timeout by the same.
ENTRY_REPRICE_SECONDS = 7.0
ENTRY_MAX_REPRICES = 2
# Entries that filled nothing do not use LIVE_MAX_TRADES_PER_DAY; attempts stop here above it.
EXTRA_UNFILLED_ATTEMPTS = 1
# 13 Nov: the entry-time broker-state read (positions + order book) must finish within this, or the
# state it saw is too old to prove the account is isolated; the entry is skipped (fail closed).
BROKER_STATE_MAX_SECONDS = 5.0
# Exit retries back off 2, 4, 8, 16, then every 30 s, until the position is closed.
EXIT_RETRY_MAX_SECONDS = 30.0
# Order-book reads before a sell with an unknown outcome is taken as never placed.
EXIT_UNKNOWN_CHECKS = 3
# ... and at least this long: three reads can pass in under two seconds at shutdown, less than an
# order can take to appear in the order book. Selling again too early would leave the account short.
OUTCOME_UNKNOWN_SECONDS = 10.0
# Consecutive broker reads showing no holding before the record is closed as flat, and how long that
# must last when the order book does not show the same: positions can show a fresh fill late, and
# closing the record then would cancel the stop of a position that is really held.
FLAT_READS_TO_CLOSE = 3
FLAT_UNEXPLAINED_SECONDS = 30.0
# While a position is open its holding is compared with the broker this often. The owner may have sold
# it in the Upstox app, and the engine's stop left behind would then open a short.
HOLDING_CHECK_SECONDS = 30.0
# A cancel is looked at after each of these waits: "cancel pending" for a second is normal.
CANCEL_WAITS = (0.3, 0.7, 1.0)
# The same "outcome unknown" email is not repeated within this time.
UNKNOWN_NOTICE_SECONDS = 600.0
# A BUY whose outcome is unknown is looked up by its tag on every poll. It is taken as never placed
# only after this long AND this many clean order-book reads without it.
UNKNOWN_ENTRY_SECONDS = 60.0
UNKNOWN_ENTRY_READS = 5
UNKNOWN_ENTRY_FIELDS = {"paper_id", "instrument", "symbol", "lots", "quantity", "entry_limit",
                        "stop_trigger", "tag", "at"}
# A missing exchange stop is placed again after 2, 4, 8, 16, then every 30 s; after this many
# failures in a row new entries halt and the owner is told once.
STOP_FAILURES_TO_HALT = 3
# A stop that ends within this long of the previous one ending counts as the same episode, even if it
# was seen working in between: the exchange may reject it only after "validation pending".
STOP_EPISODE_SECONDS = 60.0
# A live position whose paper position has been gone this long is closed.
ORPHAN_GRACE_SECONDS = 15.0
# Every order the engine sends is tagged: entry nifty-<paper id>, stopN-<id>, exitN-<id>.
# 23 Nov: a broker read that fails at START (order book / positions) is retried before the day's
# entries are halted (20 Nov: a reboot left the order tunnel down at 09:05 and one failed read
# halted the whole day). Only these connectivity halts are retried/cleared; every other halt latches.
START_READ_ATTEMPTS = 9
START_READ_RETRY_SECONDS = 20.0
CONNECTIVITY_HALTS = ("ORDER_BOOK_UNREADABLE", "BROKER_POSITIONS_UNREADABLE")
HALT_RECOVERY_SECONDS = 120.0
_ENGINE_TAG = re.compile(r"^(nifty|stop\d+|exit\d+)-(.+)$")
UNRECORDED_ENTRY = "UNRECORDED_ENTRY"


@dataclass(frozen=True)
class PaperEvent:
    """What the executor needs from a paper transition, copied at the moment it
    happened (the position object keeps changing under the engine's lock)."""

    kind: str                          # ENTRY | EXIT
    position_id: str
    instrument: str
    symbol: str
    ask: float | None
    bid: float | None
    lots: int
    quantity: int
    stop_premium: float | None
    exit_premium: float | None
    fraction: float | None             # EXIT: None = full close
    queued: float = 0.0                # time.monotonic() when the engine reported it

    @classmethod
    def of(cls, kind: str, position, fraction: float | None = None) -> "PaperEvent":
        contract = position.contract
        return cls(kind=kind, position_id=position.position_id, instrument=contract.instrument_key,
                   symbol=contract.trading_symbol, ask=contract.ask_price, bid=contract.bid_price,
                   lots=position.lots, quantity=position.quantity, stop_premium=position.stop_premium,
                   exit_premium=position.exit_premium, fraction=fraction, queued=time.monotonic())


def tick_up(price: float) -> float:
    return round(math.ceil(round(price / TICK, 6)) * TICK, 2)


def tick_down(price: float) -> float:
    return max(TICK, round(math.floor(round(price / TICK, 6)) * TICK, 2))


def fill_price(status: OrderStatus, new: int, booked_value: float) -> tuple[float, float]:
    """Price of the `new` units filled since `booked_value` was booked. Broker averages
    cover all fills so far: the new units' price is (total value - booked) / new.
    Returns (price, total value booked after this)."""
    total = status.filled_quantity * status.average_price
    return round((total - booked_value) / new, 4), total


class DryRunOrders:
    """Order client for PAPER_MODE=true: real read-only checks, simulated orders.

    place/modify/cancel never reach the broker. Fills need a live premium
    (`quote`) that crosses the order: a BUY LIMIT fills when the premium is at
    or below its limit, a SELL LIMIT when it is at or above, both at the
    premium; without a crossing premium the order keeps working (so entry
    timeouts and unfilled exits happen as they would). A MARKET sell fills at
    the premium or is rejected without one. An SL sell triggers once the premium
    is at or below its trigger; from then on it is a working sell limit (a gap
    through the limit leaves it working until the price recovers).

    Simulated orders and holdings are saved beside the day's dry record
    (`path`), so a restart resumes them. An unreadable or unsaved record sets
    `failed`, which the executor treats as a durable-state blocker."""

    def __init__(self, real: UpstoxOrderClient, path: Path | None = None) -> None:
        self.real = real
        self.path = path
        # (instrument, "BUY"|"SELL") -> fresh ask for a BUY, fresh bid for a SELL, else None.
        self.quote: Callable[[str, str], float | None] = lambda instrument, side: None
        self.orders: dict[str, dict] = {}
        self.held: dict[str, int] = {}
        self.next_id = 1
        self.failed = ""
        if path is not None and path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.orders, self.held = dict(saved["orders"]), dict(saved["held"])
                self.next_id = int(saved["next_id"])
            except (OSError, ValueError, KeyError, TypeError):
                LOGGER.exception("Dry-run order record unreadable")
                self.failed = "DRY_RECORD_UNREADABLE"   # never resume silently from a partial record

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"orders": self.orders, "held": self.held, "next_id": self.next_id}),
                           encoding="utf-8")
            for attempt in range(10):   # Windows: a reader can hold the file briefly
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    time.sleep(0.05 * (attempt + 1))
        except OSError:
            pass
        LOGGER.error("Dry-run order record not saved")
        self.failed = self.failed or "DRY_RECORD_NOT_SAVED"

    # Real, read-only.
    def registered_ips(self) -> bool:
        return self.real.registered_ips()

    def available_funds(self) -> float:
        return self.real.available_funds()

    def positions(self) -> dict[str, int]:
        self.real.positions()           # proves the broker read works; owner trades are not ours
        return {k: v for k, v in self.held.items() if v}

    # Simulated.
    def place(self, *, instrument_token: str, side: str, quantity: int, order_type: str,
              price: float, trigger_price: float = 0.0, tag: str) -> str:
        order_id = f"DRY-{self.next_id}"
        self.next_id += 1
        self.orders[order_id] = {"order_id": order_id, "instrument": instrument_token,
                                 "transaction_type": side, "quantity": int(quantity),
                                 "order_type": order_type, "price": float(price),
                                 "trigger_price": float(trigger_price), "tag": tag,
                                 "status": "trigger pending" if order_type == "SL" else "open",
                                 "triggered": False, "filled": 0, "average": 0.0}
        row = self.orders[order_id]
        if order_type == "MARKET":
            quote = self.quote(instrument_token, side)
            if quote is None or quote <= 0:
                row["status"] = REJECTED
            else:
                self._fill(row, quote)
        else:
            self._work(row)
        self._save()
        return order_id

    def modify(self, order_id: str, *, order_type: str, price: float, trigger_price: float,
               quantity: int | None = None) -> None:
        row = self._row(order_id)
        row.update(order_type=order_type, price=float(price), trigger_price=float(trigger_price))
        if quantity is not None:
            row["quantity"] = int(quantity)
        self._save()

    def cancel(self, order_id: str) -> None:
        row = self._row(order_id)
        if row["status"] not in (COMPLETE, REJECTED, CANCELLED):
            row["status"] = CANCELLED
            self._save()

    def status(self, order_id: str) -> OrderStatus:
        row = self.orders.get(order_id)
        if row is None:                 # never placed in this day's dry record
            return OrderStatus(order_id, CANCELLED, 0, 0, 0.0, "dry order unknown")
        if row["status"] not in (COMPLETE, REJECTED, CANCELLED) and self._work(row):
            self._save()
        pending = 0 if row["status"] in (COMPLETE, REJECTED, CANCELLED) else row["quantity"] - row["filled"]
        return OrderStatus(order_id, row["status"], row["filled"], pending, row["average"],
                           "dry run" if row["status"] != REJECTED else "dry run: no price")

    def order_book(self) -> list[dict]:
        """Rows shaped like Upstox's order book (the fields the executor reads)."""
        return [{"order_id": r["order_id"], "tag": r["tag"], "transaction_type": r["transaction_type"],
                 "status": r["status"], "instrument_token": r["instrument"], "quantity": r["quantity"],
                 "filled_quantity": r["filled"], "average_price": r["average"], "price": r["price"]}
                for r in self.orders.values()]

    def _row(self, order_id: str) -> dict:
        if order_id not in self.orders:
            raise OrderError(f"dry order {order_id} unknown")
        return self.orders[order_id]

    def _work(self, row: dict) -> bool:
        """Advance a working LIMIT or SL order on its executable side; True if it changed."""
        quote = self.quote(row["instrument"], row["transaction_type"])
        if quote is None or quote <= 0:
            return False
        changed = False
        if row["order_type"] == "SL" and not row["triggered"]:
            if quote > row["trigger_price"]:
                return False
            row.update(triggered=True, status="open")       # now a working sell limit
            changed = True
        buy = row["transaction_type"] == "BUY"
        if (buy and quote <= row["price"]) or (not buy and quote >= row["price"]):
            self._fill(row, quote)
            changed = True
        return changed

    def _fill(self, row: dict, price: float) -> None:
        row.update(status=COMPLETE, filled=row["quantity"], average=round(price, 2))
        sign = 1 if row["transaction_type"] == "BUY" else -1
        self.held[row["instrument"]] = self.held.get(row["instrument"], 0) + sign * row["quantity"]


@dataclass
class LiveTrade:
    paper_id: str
    instrument: str
    symbol: str
    lots: int
    quantity: int                      # units ordered
    entry_order_id: str
    entry_limit: float
    stop_trigger: float
    placed_at: str
    state: str = PENDING_ENTRY
    filled: int = 0                    # units bought
    entry_price: float = 0.0
    remaining: int = 0                 # units still held
    stop_order_id: str = ""
    stop_seen: int = 0                 # fills of the current stop already booked
    stop_value: float = 0.0            # and their value (broker averages are cumulative)
    stop_count: int = 0                # stops placed: each gets its own tag
    stop_unknown_tag: str = ""         # a stop that may or may not be at the exchange
    stop_unknown_checks: int = 0
    stop_unknown_at: str = ""
    exit_order_id: str = ""            # an exit SELL that may still be working
    exit_seen: int = 0                 # its fills already booked
    exit_value: float = 0.0
    sold: int = 0
    sold_value: float = 0.0
    charges: float = 0.0
    closed_at: str = ""
    note: str = ""
    # Exit intent (8 Nov): saved, so a failure or a restart never loses it.
    exit_pending: bool = False
    exit_keep: int = 0                 # units to keep once the exit is done (0 = all out)
    exit_reason: str = ""
    exit_attempts: int = 0
    exit_retry_at: str = ""
    exit_unknown_tag: str = ""         # a sell that may or may not be at the exchange
    exit_unknown_checks: int = 0
    exit_unknown_at: str = ""
    flat_reads: int = 0
    flat_since: str = ""
    sell_count: int = 0                # exit sells sent; never reset, so every tag is unique
    # Entry repricing (12 Nov): highest limit allowed (0 = never reprice), reprices sent.
    entry_cap: float = 0.0
    reprices: int = 0
    priced_at: str = ""                # when the entry limit was last set
    # Every broker order id this trade has accounted for (entry, stops, exits), kept
    # after they end: restart reconciliation never adopts one of them again.
    orders_seen: list[str] = field(default_factory=list)

    def saw(self, order_id: str) -> None:
        if order_id and order_id not in self.orders_seen:
            self.orders_seen.append(order_id)

    def realised(self) -> float:
        return self.sold_value - self.sold * self.entry_price - self.charges

    def unrealised(self, premium: float | None) -> float:
        if not self.remaining or premium is None:
            return 0.0
        return (premium - self.entry_price) * self.remaining


@dataclass
class DayBook:
    day: str
    trades: list[LiveTrade] = field(default_factory=list)
    halted: str = ""                   # non-empty = no new entries today
    done: str = ""                     # loss limit / profit lock reached today
    # rc-.47: paper ids whose real entry was skipped before any order was sent. Their paper
    # result is not a real loss, so it does not count toward the consecutive-loss streak.
    skipped: list[str] = field(default_factory=list)
    # A BUY that may or may not be at the exchange: saved just before it is sent, kept while it has no
    # readable answer and has not been found by its tag. Counted as exposure wherever this file is read.
    unknown_entry: dict = field(default_factory=dict)


class LiveExecutor:
    def __init__(self, settings: Settings, orders: UpstoxOrderClient,
                 notify: Callable[[str, str], object], day: date,
                 clock: Callable[[], datetime] = now_ist,
                 sleep: Callable[[float], None] = time.sleep,
                 folder: Path | None = None, dry: bool = False) -> None:
        self.settings = settings
        self.cfg = settings.live
        self.orders = orders
        self.dry = dry
        self._notify = notify
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.RLock()
        self.folder = folder if folder is not None else settings.storage.data_path() / day.isoformat()
        suffix = "_dry" if dry else ""          # a dry record can never be mistaken for a real one
        self.state_path = self.folder / f"live_state{suffix}.json"
        self.log_path = self.folder / f"live_orders{suffix}.jsonl"
        self.kill_path = settings.storage.data_path() / "LIVE_STOP"
        # rc-.42: a signed same-day pre-open PASS is required before every new REAL entry.
        self.gate_key_path = preopen.default_key_path()
        self.gate_root = PROJECT_ROOT
        # Codex 13 Nov: the code this PROCESS is running, captured once when this module was imported
        # (not per executor: the runner rebuilds the executor at a day roll); a PASS is accepted only
        # for exactly this code, so a deploy needs a restart before real entries resume.
        self.gate_running_code = _CODE_AT_IMPORT
        self._gate_notified = ""
        self._isolation_notified = ""
        self.persist_failed = ""        # in memory: needs no disk to block entries
        self.book = self._load(day)
        # rc-.47: immutable snapshot of never-filled paper ids, replaced atomically so the paper
        # engine reads it without waiting for self.lock (held across broker I/O by the worker).
        self._unfilled: frozenset[str] = frozenset()
        self._publish_unfilled()
        self._last_premium: dict[str, float] = {}
        # Paper transitions arrive here and are worked on the executor's own
        # thread: broker round-trips never hold the engine's position lock
        # (its risk worker latches after a 2 s monitoring gap).
        self.events: queue.Queue[PaperEvent] = queue.Queue()
        self.premium_source: Callable[[str], float | None] = lambda instrument: None
        # Dry run only: the executable side (ask for BUY, bid for SELL) used for simulated fills.
        self.quote_source: Callable[[str, str], float | None] = lambda instrument, side: None
        # Set by the runner once the paper state is recovered: True/False = the paper
        # position is/is not open; None = unknown (never acted on).
        self.paper_open: Callable[[str], bool | None] = lambda paper_id: None
        self._orphan_since: dict[str, datetime] = {}
        # paper id -> [consecutive missing-stop failures, earliest next attempt]
        self._stop_failures: dict[str, list] = {}
        self._no_stop_told: set[str] = set()    # owner told, until a stop stays accepted
        self._holding_checked: dict[str, datetime] = {}
        self._unknown_told: dict[str, datetime] = {}
        self.worker: threading.Thread | None = None
        self.stopping = threading.Event()

    # ----------------------------------------------------------------- worker

    def on_entry(self, position) -> None:
        """Engine hook (under its lock): record the transition and return at once.
        Never raises into the paper engine; a lost event latches new entries closed."""
        self._queue("ENTRY", position, None)

    def on_exit(self, position, fraction: float | None = None) -> None:
        self._queue("EXIT", position, fraction)

    def _queue(self, kind: str, position, fraction: float | None) -> None:
        try:
            self.events.put(PaperEvent.of(kind, position, fraction))
        except Exception as error:
            LOGGER.exception("Live mirror could not record a paper %s", kind)
            self.persist_failed = self.persist_failed or f"PAPER_{kind}_NOT_RECORDED: {type(error).__name__}"
            self.notify(f"paper {kind.lower()} not followed",
                        f"The mirror could not read paper position {getattr(position, 'position_id', '?')}. "
                        "New entries are stopped; check any open position in the Upstox app.")

    def start_worker(self) -> None:
        self.worker = threading.Thread(target=self._run, name="live-executor", daemon=True)
        self.worker.start()

    def _run(self) -> None:
        while not self.stopping.is_set():
            try:
                self.step(POLL_INTERVAL_SECONDS)
                self.recover_connectivity_halt()
            except Exception:           # exits and stop checks must keep running
                LOGGER.exception("Live executor step failed")
                self.persist_failed = self.persist_failed or "STEP_FAILED"
                time.sleep(POLL_INTERVAL_SECONDS)

    def step(self, wait: float = 0.0) -> None:
        """Handle every queued transition, then one poll. Never raises."""
        try:
            event = self.events.get(timeout=wait) if wait else self.events.get_nowait()
        except queue.Empty:
            event = None
        while event is not None:
            try:
                self._handle(event)
            finally:
                self.events.task_done()
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                event = None
        trade = self.open_trade()
        premium = None
        if trade is not None:
            try:
                premium = self.premium_source(trade.instrument)
            except Exception:
                premium = None
        self.poll(self.clock(), premium)

    def drain(self, timeout: float) -> bool:
        """Shutdown: wait until every queued transition has been worked."""
        deadline = time.monotonic() + timeout
        while self.events.unfinished_tasks and time.monotonic() < deadline:
            if self.worker is None or not self.worker.is_alive():
                self.step()
            else:
                time.sleep(0.2)
        return not self.events.unfinished_tasks

    def close_all(self, reason: str, timeout: float = 60.0) -> bool:
        """Close any live position now (session stopping or unable to start: nothing
        else would manage it). Works the exit until flat or `timeout`; True when flat."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                # Re-applied every round: a pending buy that fills later is exited too.
                with self.lock:
                    if self.book.unknown_entry:
                        self._resolve_unknown_entry()
                    trade = self.open_trade()
                    if trade is not None and trade.state == PENDING_ENTRY:
                        self._settle_entry(trade, force=True)
                    if trade is not None and trade.state == OPEN and not (trade.exit_pending
                                                                         and trade.exit_keep == 0):
                        self._event("FORCED_EXIT", symbol=trade.symbol, reason=reason)
                        self._exit(trade, trade.remaining, None, reason)
            except Exception as error:
                LOGGER.exception("Forced live exit failed")
                self.halt(f"FORCED_EXIT_ERROR: {type(error).__name__}: {error}")
            if self.flat() or time.monotonic() >= deadline:
                break
            if self.worker is None or not self.worker.is_alive():
                self.step()
            if not self.flat():
                self.sleep(0.5)
        return self.flat()

    def flat(self) -> bool:
        """Nothing open, and no BUY whose outcome is still unknown."""
        return self.open_trade() is None and not self.book.unknown_entry

    def _handle(self, event: PaperEvent) -> None:
        try:
            with self.lock:
                if event.kind == "ENTRY":
                    self._enter(event)
                else:
                    self._paper_exit(event)
        except Exception as error:
            LOGGER.exception("Live %s failed", event.kind)
            self.halt(f"{event.kind}_ERROR: {type(error).__name__}: {error}")
            if event.kind == "EXIT":
                self.notify("EXIT MAY HAVE FAILED",
                            "The engine keeps retrying a saved exit on every poll; if the paper exit "
                            "was lost, the position is closed once the paper position is seen gone. "
                            "You can also close it in the Upstox app.")

    # ------------------------------------------------------------- persistence

    def _load(self, day: date) -> DayBook:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            trades = [LiveTrade(**t) for t in raw.get("trades", [])]
            halted = raw.get("halted", "")
            skipped = raw.get("skipped", [])
            if not isinstance(skipped, list) or not all(isinstance(item, str) for item in skipped):
                # Codex rc-.47 round 6: keep every readable trade (ownership, stops, exits, P&L);
                # only the skip list is unknown, so nothing is exempt from the loss streak and
                # new real entries stay latched.
                LOGGER.error("Live state: skipped list unreadable; kept trades, halted new entries")
                skipped = []
                if not halted or str(halted).startswith(CONNECTIVITY_HALTS):
                    halted = "STATE_UNREADABLE: skipped"     # latching: START can never clear it
            unknown = raw.get("unknown_entry") or {}
            if not isinstance(unknown, dict) or (unknown and not UNKNOWN_ENTRY_FIELDS <= set(unknown)):
                LOGGER.error("Live state: unknown-entry record unreadable; halted new entries")
                unknown, halted = {}, "STATE_UNREADABLE: unknown_entry"
            return DayBook(day=raw.get("day", day.isoformat()), trades=trades,
                           halted=halted, done=raw.get("done", ""),
                           skipped=list(skipped), unknown_entry=unknown)
        except FileNotFoundError:
            return DayBook(day=day.isoformat())
        except Exception as error:      # a damaged record must not be guessed at
            LOGGER.exception("Live state unreadable")
            return DayBook(day=day.isoformat(), halted=f"STATE_UNREADABLE: {type(error).__name__}")

    def _save(self) -> None:
        """Never raises. A failed write latches new entries closed in memory;
        orders already at the broker keep being managed."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self.book), indent=1), encoding="utf-8")
            for attempt in range(10):  # Windows: a reader can hold the file briefly
                try:
                    os.replace(tmp, self.state_path)
                    return
                except PermissionError:
                    time.sleep(0.05 * (attempt + 1))
            raise OSError("live_state.json could not be replaced")
        except Exception as error:
            LOGGER.exception("Live state write failed")
            if not self.persist_failed:
                self.persist_failed = f"STATE_WRITE_FAILED: {type(error).__name__}"
                self.notify("state not saved", "The live order record could not be written. New real entries "
                            "are stopped; open positions are still managed. Check disk space and the data folder.")

    def _skip(self, paper_id: str, kind: str, **fields) -> None:
        """Record that this paper entry never became a real order, then log the event."""
        with self.lock:
            if paper_id and paper_id not in self.book.skipped:
                self.book.skipped.append(paper_id)
                self._save()
                self._publish_unfilled()
        self._event(kind, paper_id=paper_id, **fields)

    def _publish_unfilled(self) -> None:
        """Rebuild the snapshot from the book (caller holds self.lock, or is __init__)."""
        self._unfilled = frozenset(i for i in self.book.skipped if i)

    def live_unfilled(self, paper_id: str) -> bool:
        """True only when this paper entry was SKIPPED before any order was sent
        (ENTRY_SKIPPED: provably nothing at the broker). A rejected placement or a BUY
        that ended unfilled still counts (the broker reply may be ambiguous, Codex rc-.47),
        as do unknown and pending entries: the conservative answer for the loss streak.
        Lock-free: reads the last published snapshot, never waits on broker I/O."""
        if self.dry or not paper_id:
            return False
        return paper_id in self._unfilled

    def _event(self, kind: str, **fields) -> None:
        row = {"at": self.clock().isoformat(), "event": kind, **fields}
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, default=str) + "\n")
        except OSError:
            LOGGER.exception("Live order log write failed")
        LOGGER.info("LIVE %s %s", kind, fields)

    def notify(self, subject: str, body: str) -> None:
        if self.dry:                    # dry run: the record is the jsonl; no email
            LOGGER.info("DRY RUN notice (not sent): %s | %s", subject, body.replace("\n", " "))
            return
        try:
            self._notify(f"LIVE: {subject}", body)
        except Exception:
            LOGGER.exception("Live notification failed")

    def halt(self, reason: str, quiet: bool = False) -> None:
        with self.lock:
            connectivity = reason.startswith(CONNECTIVITY_HALTS)
            if connectivity:
                self._connectivity_failed = True     # this START's re-test failed (see start())
            current = self.book.halted
            # _save never raises, so halting always latches. 23 Nov: a safety halt REPLACES a
            # connectivity halt (which may later be cleared); once a safety halt is set it stays.
            if current and not (current.startswith(CONNECTIVITY_HALTS) and not connectivity):
                return
            self.book.halted = reason
            self._save()
            self._event("HALT", reason=reason)
            if not quiet or not connectivity:
                self.notify("new entries stopped",
                            f"{reason}\nOpen live positions are still managed. Check the Upstox app.")

    def recover_connectivity_halt(self, now: float | None = None) -> bool:
        """23 Nov: while entries are halted only because a broker read failed at START, re-run
        the START reconciliation every HALT_RECOVERY_SECONDS (one read each, no waiting). When
        the reads succeed the halt is cleared; a repeat failure re-halts silently. True = cleared."""
        if not self.book.halted.startswith(CONNECTIVITY_HALTS):
            return False
        now = time.monotonic() if now is None else now
        if now - getattr(self, "_last_halt_recovery", float("-inf")) < HALT_RECOVERY_SECONDS:
            return False
        self._last_halt_recovery = now
        self.start(attempts=1, quiet=True)
        return not self.book.halted

    # ---------------------------------------------------------------- summary

    def open_trade(self) -> LiveTrade | None:
        return next((t for t in self.book.trades if t.state in (PENDING_ENTRY, OPEN)), None)

    def day_pnl(self, premium: float | None = None) -> float:
        total = sum(t.realised() for t in self.book.trades)
        trade = self.open_trade()
        if trade is not None:
            total += trade.unrealised(premium if premium is not None
                                      else self._last_premium.get(trade.instrument))
        return round(total, 2)

    def status(self) -> dict:
        trade = self.open_trade()
        return {"mode": "DRY RUN" if self.dry else "LIVE", "halted": self.book.halted, "done": self.book.done,
                "trades": len(self.book.trades), "day_pnl": self.day_pnl(),
                "open": None if trade is None else {"symbol": trade.symbol, "state": trade.state,
                                                    "remaining": trade.remaining}}

    def entry_blockers(self) -> list[str]:
        blockers = []
        if self.kill_path.exists():
            blockers.append("LIVE_STOP file present")
        if self.book.halted:
            blockers.append(f"halted: {self.book.halted}")
        if self.persist_failed:
            blockers.append(f"record not durable: {self.persist_failed}")
        if self.dry and getattr(self.orders, "failed", ""):
            blockers.append(f"dry order record not durable: {self.orders.failed}")
        if self.book.done:
            blockers.append(f"day finished: {self.book.done}")
        if self.open_trade() is not None:
            blockers.append("a live position is already open")
        if self.book.unknown_entry:
            blockers.append("an earlier BUY has an unknown outcome")
        entered = sum(1 for t in self.book.trades if t.state != NOT_FILLED)
        if entered >= self.cfg.max_trades_per_day:
            blockers.append(f"{entered} live trades today (max {self.cfg.max_trades_per_day})")
        attempts = self.cfg.max_trades_per_day + EXTRA_UNFILLED_ATTEMPTS
        if len(self.book.trades) >= attempts:
            blockers.append(f"{len(self.book.trades)} live entry attempts today (max {attempts})")
        if not self.dry:
            reason = self.gate_reason()
            if reason is not None:
                blockers.append(reason)
        return blockers

    def gate_reason(self) -> str | None:
        """None only for a valid, signed PASS for today's IST date issued for the code and
        configuration this engine is running. Any error blocks (fail-closed). Read fresh before
        every entry: nothing is cached, so a restart or a later gate run is always seen."""
        now = self.clock()
        try:
            reason = preopen.verify(
                preopen.artifact_path(self.settings.storage.data_path(), now.date().isoformat()),
                preopen.load_key(self.gate_key_path), now, root=self.gate_root,
                reprice_enabled=self.cfg.entry_reprice_enabled,
                capital_allocation=self.cfg.capital_allocation,
                running_code=self.gate_running_code)
        except Exception as error:      # never let a gate bug open the door
            reason = f"pre-open gate check error: {type(error).__name__}"
        if reason is not None and self._gate_notified != now.date().isoformat():
            self._gate_notified = now.date().isoformat()
            self.notify("real entries blocked by the pre-open gate",
                        f"{reason}. Paper trading continues; open positions are still managed.")
        return reason

    def isolation_reason(self) -> str | None:
        """Entry-time account isolation (13 Nov, after rc-.42's first-morning review): the pre-open
        gate proves the account was flat at 08:50, not that it still is. Before every new REAL BUY the
        broker's positions and working orders are read fresh; the account must hold nothing and have
        nothing working, because this is only reached when the engine itself has no open trade.

        * Anything the engine does not own (manual position or order) blocks; it is never touched.
        * Anything the engine does own but believes finished (a stop or exit still cancelling, a
          position the record calls closed) blocks too: the broker has not caught up yet.
        * An unreadable, malformed or slow answer blocks (fail closed).
        Read-only: it never cancels, modifies or closes anything, and only the entry path calls it,
        so stops, exits, polling and restart reconciliation are unaffected. Not run in DRY RUN."""
        if self.dry:
            return None
        started = time.monotonic()
        try:
            held, working = self.orders.broker_state()
        except (OrderError, OrderUncertain) as error:
            reason = f"broker state unavailable ({error}): account isolation not proven"
        except Exception as error:      # never let a check bug open the door
            reason = f"broker state check error: {type(error).__name__}"
        else:
            elapsed = time.monotonic() - started
            reason = None
            if elapsed > BROKER_STATE_MAX_SECONDS:
                reason = f"broker state read took {elapsed:.1f}s: too stale to prove isolation"
            else:
                ours = {t.instrument for t in self.book.trades}
                known = {oid for t in self.book.trades
                         for oid in (t.entry_order_id, t.stop_order_id, t.exit_order_id, *t.orders_seen) if oid}
                problems = []
                for instrument, quantity in sorted(held.items()):
                    token = instrument.split(" [", 1)[0]         # "<instrument> [<product>]"
                    owner = "engine record says closed" if token in ours else "not opened by the engine"
                    problems.append(f"position {instrument} x{quantity} ({owner})")
                for row in working:
                    order_id = str(row.get("order_id"))
                    owner = ("engine order still working" if order_id in known
                             else "engine-tagged order not in the record" if _ENGINE_TAG.match(str(row.get("tag") or ""))
                             else "manual order")
                    problems.append(f"working order {order_id} {row.get('transaction_type') or '?'} "
                                    f"{row.get('status')} ({owner})")
                if problems:
                    reason = ("account not isolated: " + "; ".join(problems[:4])
                              + (f" (+{len(problems) - 4} more)" if len(problems) > 4 else "")
                              + ". Nothing is cancelled or closed")
        if reason is not None:
            today = self.clock().date().isoformat()
            if self._isolation_notified != today:
                self._isolation_notified = today
                self.notify("real entry skipped: account not isolated",
                            f"{reason}. Paper trading continues; the engine never touches manual positions "
                            "or orders. Further skips today are logged only.")
        return reason

    def engine_exposure(self) -> float:
        """Rupees the engine has committed: open quantity at its fill price plus any working
        entry at its limit. One position at a time is enforced elsewhere; this is the backstop."""
        total = 0.0
        for trade in self.book.trades:
            if trade.state == OPEN:
                total += trade.entry_price * trade.remaining
            elif trade.state == PENDING_ENTRY:
                total += trade.entry_price * trade.filled + trade.entry_limit * max(trade.quantity - trade.filled, 0)
        return total

    # ------------------------------------------------------------------ start

    def _explained_by_fill(self, trade: LiveTrade) -> bool:
        """Recovery grace: re-read positions once (no booking, no order placed). True when the
        record and the broker now agree, or the re-read fails (stays halted, re-tested later).
        Still different -> False: the caller applies START's normal mismatch handling."""
        try:
            again = self._broker_read(getattr(self.orders, "positions_checked", self.orders.positions),
                                      1, "positions")
        except (OrderError, OrderUncertain):
            return True                     # unreadable: stays halted, re-tested next cycle
        return again.get(trade.instrument, 0) == trade.remaining

    def _exposed(self) -> bool:
        return any(t.state in (OPEN, PENDING_ENTRY) or t.exit_pending for t in self.book.trades)

    def _broker_shows_exposure(self) -> bool:
        """Before a long order-book wait: a readable non-zero broker position means possible
        crash-time exposure, so START returns and the worker/watchdog take over. Unreadable
        positions (e.g. tunnel down) keep the wait: nothing could be managed meanwhile anyway."""
        try:
            return bool(getattr(self.orders, "positions_checked", self.orders.positions)())
        except Exception:                   # noqa: BLE001
            return False

    def _settle_pending(self) -> None:
        for trade in self.book.trades:
            if trade.state == PENDING_ENTRY:
                try:
                    self._settle_entry(trade, force=True)
                except (ValueError, TypeError, OverflowError, AttributeError) as error:
                    # 23 Nov: a malformed status reply never aborts START; the trade stays
                    # pending (tracked) and the worker retries it.
                    LOGGER.warning("pending entry %s unreadable at start (%s)", trade.entry_order_id,
                                   type(error).__name__)
                    self._connectivity_failed = True

    def _broker_read(self, read: Callable[[], Any], attempts: int, what: str,
                     probe: Callable[[], bool] | None = None) -> Any:
        """One broker read, retried `attempts` times START_READ_RETRY_SECONDS apart (23 Nov).
        Between tries, recorded pending entries are settled so a fill gets its exchange stop
        without waiting for the whole retry sequence. Malformed replies count as unreadable.
        Raises OrderError carrying only the error class (never broker-supplied text)."""
        for attempt in range(1, max(attempts, 1) + 1):
            try:
                return read()
            except (OrderError, OrderUncertain, ValueError, TypeError, AttributeError) as error:
                kind = type(error).__name__
                if attempt >= attempts:
                    raise OrderError(f"{what} read failed ({kind})") from None
                LOGGER.warning("%s unreadable at start (attempt %d/%d, %s); retrying in %.0f s",
                               what, attempt, attempts, kind, START_READ_RETRY_SECONDS)
                self._settle_pending()
                if self._exposed() or (probe is not None and probe()):
                    # Live exposure found: return now so the worker/watchdog can manage it;
                    # the halt is re-tested every HALT_RECOVERY_SECONDS.
                    raise OrderError(f"{what} read failed ({kind})") from None
                self.sleep(START_READ_RETRY_SECONDS)

    def start(self, attempts: int = START_READ_ATTEMPTS, quiet: bool = False) -> list[str]:
        """Reconcile the day's record with the broker before any new entry."""
        with self.lock:
            notes = []
            # 23 Nov: a halt caused only by an unreadable broker at an earlier START stays set
            # (and saved) during this re-test; it is cleared at the end only if both reads worked
            # and no safety halt replaced it.
            earlier = self.book.halted if self.book.halted.startswith(CONNECTIVITY_HALTS) else ""
            if earlier:
                # A legacy saved reason may carry broker text: keep only its code from here on.
                earlier = self.book.halted = earlier.split(":", 1)[0].strip()
                self._save()
            self._connectivity_failed = False
            self._reconcile_incomplete = False
            self.reconciled = False
            # With a real position (or an exit) already recorded, START never waits between reads:
            # the worker must start and keep managing it; the halt is then re-tested every 120 s.
            if self._exposed():
                attempts = 1
            self._start_attempts, self._start_quiet = attempts, quiet
            try:
                if not self.orders.registered_ips():
                    self.halt("NO_STATIC_IP_REGISTERED: Upstox rejects API orders without one")
            except Exception as error:      # noqa: BLE001 - malformed replies must not abort START
                notes.append(f"static IP check failed ({type(error).__name__})")
            # 9 Nov (watchdog): a crash can fall between an order reaching the broker
            # and its id being saved. Today's order book is matched to the record by
            # tag first, so nothing the engine sent is left untracked or sent twice.
            self._reconcile_orders(notes)
            # Pending entries are settled FIRST: a fill during the restart must be
            # in the holdings that the open trades are compared with.
            if self.book.unknown_entry:
                self._resolve_unknown_entry()
            self._settle_pending()
            if self.book.unknown_entry or any(t.state == PENDING_ENTRY for t in self.book.trades):
                self._reconcile_incomplete = True     # 23 Nov: unresolved BUY -> not reconciled
            for trade in self.book.trades:
                if trade.state == OPEN and trade.note == UNRECORDED_ENTRY and not trade.exit_pending:
                    # Its paper decision and stop are unknown: closed, never managed blind.
                    self._exit(trade, trade.remaining, None, "unrecorded entry found after restart")
            try:
                held = self._broker_read(getattr(self.orders, "positions_checked", self.orders.positions),
                                         attempts, "positions")
                if not isinstance(held, dict):
                    raise OrderError("positions read failed (malformed)")
            except (OrderError, OrderUncertain) as error:
                self.halt(f"BROKER_POSITIONS_UNREADABLE: {error}", quiet=quiet)
                return notes + [f"positions unreadable: {error}"]
            for trade in self.book.trades:
                if trade.state == OPEN:
                    broker = held.get(trade.instrument, 0)
                    if broker == trade.remaining:
                        notes.append(f"resumed {trade.symbol} x{trade.remaining}")
                    elif earlier and quiet and self._explained_by_fill(trade):
                        # 23 Nov: in-session recovery re-reads once before judging; a difference that
                        # resolves is a fill in flight (stays halted, re-tested next cycle).
                        self._connectivity_failed = True
                        notes.append(f"{trade.symbol}: positions changed during recovery; re-test later")
                    elif broker == 0:
                        self._settle_stop(trade)
                        if trade.state == OPEN:
                            self.halt(f"RECORD_SAYS_OPEN_BROKER_FLAT: {trade.symbol}")
                    else:
                        self.halt(f"POSITION_MISMATCH {trade.symbol}: record {trade.remaining}, broker {broker}")
            ours = {t.instrument for t in self.book.trades if t.state == OPEN}
            others = [k for k in held if k not in ours]
            if others:
                # The owner's own manual trades: never touched, only noted.
                notes.append(f"{len(others)} position(s) not opened by the engine left alone")
            if (earlier and self.book.halted == earlier and not self._connectivity_failed
                    and not self._reconcile_incomplete):
                self.book.halted = ""
                code = earlier.split(":", 1)[0].strip()      # fixed code only: never saved broker text
                notes.append(f"earlier halt cleared, broker reads OK again ({code})")
                self._event("HALT_CLEARED", reason=code)
                self.notify("new entries resumed",
                            f"Broker reads succeed again; the earlier halt is cleared: {code}")
            self.reconciled = not (self._connectivity_failed or self._reconcile_incomplete)
            self._save()
            self._event("START", notes=notes, halted=self.book.halted)
            return notes

    def _reconcile_orders(self, notes: list[str]) -> None:
        """Adopt or cancel today's engine-tagged orders the record does not know."""
        try:
            rows = self._broker_read(getattr(self.orders, "order_book_checked", self.orders.order_book),
                                     getattr(self, "_start_attempts", START_READ_ATTEMPTS), "order book",
                                     probe=self._broker_shows_exposure)
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise OrderError("order book read failed (malformed)")
        except (OrderError, OrderUncertain) as error:
            self.halt(f"ORDER_BOOK_UNREADABLE: {error}", quiet=getattr(self, "_start_quiet", False))
            notes.append(f"order book unreadable: {error}")
            return
        known = {oid for t in self.book.trades
                 for oid in (t.entry_order_id, t.stop_order_id, t.exit_order_id, *t.orders_seen) if oid}
        for row in rows:
            match = _ENGINE_TAG.match(str(row.get("tag") or ""))
            order_id = str(row.get("order_id") or "")
            if match is None or not order_id or order_id in known:
                continue                # the owner's own orders carry no engine tag
            if self.book.unknown_entry and str(row.get("tag")) == self.book.unknown_entry.get("tag"):
                continue                # recorded, with its real stop: _resolve_unknown_entry adopts it
            kind, paper_id = match.group(1), match.group(2)
            known.add(order_id)
            trade = next((t for t in self.book.trades if t.paper_id.startswith(paper_id)), None)
            working = str(row.get("status") or "").lower() not in (COMPLETE, REJECTED, CANCELLED)
            if trade is not None and not trade.orders_seen and not working:
                # A record from before 9 Nov has no order list: an order that has ended may
                # already be booked. Only working ones are adopted; broker positions decide.
                continue
            if kind == "nifty":
                if trade is None:
                    self._adopt_entry(row, order_id, paper_id, notes)
                elif working:
                    self._cancel_stray(order_id, "second BUY for a recorded trade", notes)
                continue
            if trade is None or trade.state != OPEN:
                if working:
                    self._cancel_stray(order_id, f"{kind} for no open trade", notes)
                continue
            if kind.startswith("stop") and not trade.stop_order_id:
                trade.stop_order_id, trade.stop_seen, trade.stop_value = order_id, 0, 0.0
                trade.stop_unknown_tag, trade.stop_unknown_checks = "", 0
                trade.saw(order_id)
                self._event("STOP_ADOPTED", order_id=order_id, symbol=trade.symbol)
                notes.append(f"stop {order_id} found after restart")
            elif kind.startswith("exit") and not trade.exit_order_id:
                trade.exit_order_id, trade.exit_seen, trade.exit_value = order_id, 0, 0.0
                trade.exit_unknown_tag, trade.exit_unknown_checks = "", 0
                trade.saw(order_id)
                if not trade.exit_pending:
                    trade.exit_pending, trade.exit_keep = True, 0
                    trade.exit_reason = "exit found after restart"
                self._event("EXIT_ADOPTED", order_id=order_id, symbol=trade.symbol)
                notes.append(f"exit {order_id} found after restart")
            elif working:
                self._cancel_stray(order_id, f"extra {kind} beside the recorded one", notes)
        self._save()

    def _adopt_entry(self, row: dict, order_id: str, paper_id: str, notes: list[str]) -> None:
        """A BUY the record never saved: recorded as pending (settled, then closed by start())."""
        try:
            quantity = int(float(row.get("quantity") or row.get("filled_quantity") or 0))
            price = float(row.get("price") or row.get("average_price") or 0.0)
            if not math.isfinite(price):
                raise ValueError("price")
        except (TypeError, ValueError, OverflowError):
            # 23 Nov: a malformed row never crashes START; entries halt and recovery re-reads.
            self.halt("ORDER_BOOK_UNREADABLE: malformed engine order row")
            notes.append(f"order {order_id} unreadable; entries halted")
            return
        trade = LiveTrade(paper_id=paper_id, instrument=str(row.get("instrument_token") or ""),
                          symbol=str(row.get("trading_symbol") or row.get("instrument_token") or "?"),
                          lots=1, quantity=quantity, entry_order_id=order_id, entry_limit=price,
                          # Emergency protection only: the paper stop was never saved.
                          stop_trigger=tick_down(price * 0.7) if price > 0 else TICK,
                          placed_at=self.clock().isoformat(), note=UNRECORDED_ENTRY)
        trade.saw(order_id)
        self.book.trades.append(trade)
        self.halt(f"UNRECORDED_ENTRY {trade.symbol} {order_id}")
        self._event("ENTRY_ADOPTED", order_id=order_id, paper_id=paper_id, qty=quantity)
        notes.append(f"unrecorded BUY {order_id} found after restart: settled, then closed")
        self.notify("unrecorded order found after restart",
                    f"BUY {order_id} ({trade.symbol}) reached the broker but was never recorded. "
                    "It is cancelled if still open; anything filled is closed now.")

    def _cancel_stray(self, order_id: str, why: str, notes: list[str]) -> None:
        try:
            self.orders.cancel(order_id)
        except (OrderError, OrderUncertain) as error:
            # 23 Nov: fixed code + error class only (broker text never reaches state/log/mail).
            self.halt(f"STRAY_ORDER_NOT_CANCELLED {order_id}: {type(error).__name__}")
            self._reconcile_incomplete = True     # the watchdog must not report flat
            notes.append(f"stray order {order_id} NOT cancelled ({why})")
            return
        self._event("STRAY_CANCELLED", order_id=order_id, why=why)
        notes.append(f"stray order {order_id} cancelled ({why})")

    # ------------------------------------------------------------------ entry

    def _enter(self, position: PaperEvent) -> None:
        blockers = self.entry_blockers()
        if not blockers:
            # Codex 13 Nov: the broker reads come FIRST, so the signal-age check and the fresh ask
            # below are taken after them, never before (a slow read cannot carry an expired signal
            # or an old price into the BUY). Skipped when something already blocks (no wasted reads).
            isolation = self.isolation_reason()
            if isolation is not None:
                blockers.append(isolation)
        if position.stop_premium is None or position.stop_premium <= 0:
            blockers.append("paper position has no premium stop")
        planned = position.ask if position.ask and position.ask > 0 else None
        fresh = self._fresh_ask(position.instrument)
        ask = fresh if fresh is not None else planned
        cap = None
        if ask is None:
            blockers.append("no live ask price")
        elif planned is not None:
            cap = tick_down(planned * (1 + self.cfg.entry_max_slippage_percent / 100))
            if ask > cap:
                blockers.append(f"ask {ask:.2f} is more than {self.cfg.entry_max_slippage_percent:g}% "
                                f"above the signal's {planned:.2f}: not chased")
        if time.monotonic() - position.queued > ENTRY_MAX_DELAY_SECONDS:
            blockers.append("paper entry is too old to follow")
        if blockers:
            self._skip(position.position_id, "ENTRY_SKIPPED", reasons=blockers)
            return
        lot_size = max(position.quantity // max(position.lots, 1), 1)
        limit = tick_up(ask)
        cap = max(cap or limit, limit)
        trigger = tick_down(position.stop_premium)
        stop_limit = tick_down(trigger * (1 - self.cfg.stop_limit_buffer_percent / 100))
        try:
            funds = self.orders.available_funds()
        except (OrderError, OrderUncertain) as error:
            self._skip(position.position_id, "ENTRY_SKIPPED",
                       reasons=[f"funds unknown: {type(error).__name__}"])
            return
        budget = self.cfg.day_loss_limit + min(self.day_pnl(), 0.0)
        # rc-.42 capital isolation: the order's spend at its limit (quantity x limit + buy charges) plus
        # the engine's existing exposure must fit the allocation; with repricing enabled the reprice cap
        # is then lowered until a repriced fill fits too. Checked in addition to, never instead of, the
        # broker's available funds.
        allocation_left = self.cfg.capital_allocation - self.engine_exposure()

        def cost_and_worst(price: float, qty: int) -> tuple[float, float]:
            buy = order_charges(price, qty, BUY, self.settings)
            return (price * qty + buy,
                    (price - stop_limit) * qty + buy + order_charges(stop_limit, qty, SELL, self.settings))

        lots = min(position.lots, self.cfg.max_lots)
        while lots > 0:
            cost, worst = cost_and_worst(limit, lots * lot_size)
            if cost <= funds and worst <= budget and cost <= allocation_left:
                break
            lots -= 1
        if lots > 0:
            # The reprice cap comes down until this size still fits funds, the day budget and the
            # allocation, so a repriced fill can never break any of them.
            while cap > limit and (any(a > b for a, b in zip(cost_and_worst(cap, lots * lot_size),
                                                              (funds, budget)))
                                   or cost_and_worst(cap, lots * lot_size)[0] > allocation_left):
                cap = round(cap - TICK, 2)
        if lots <= 0:
            # 9 Nov: say which limit stopped it (the balance itself is never logged).
            qty = lot_size
            cost, worst = cost_and_worst(limit, qty)
            reasons = []
            if cost > funds:
                reasons.append(f"available funds below one lot (needs about Rs {cost:,.0f})")
            if worst > budget:
                reasons.append(f"one lot risks about Rs {worst:,.0f}, more than the remaining "
                               f"day-loss budget Rs {budget:,.0f}")
            if cost > allocation_left:
                reasons.append(f"one lot costs about Rs {cost:,.0f}, more than the remaining "
                               f"capital allocation Rs {max(allocation_left, 0.0):,.0f} "
                               f"(LIVE_CAPITAL_ALLOCATION {self.cfg.capital_allocation:,.0f})")
            self._skip(position.position_id, "ENTRY_SKIPPED", reasons=reasons)
            self.notify("entry skipped", f"{position.symbol}: " + "; ".join(reasons) + ".")
            return
        qty = lots * lot_size
        tag = f"nifty-{position.position_id}"[:40]
        # Saved BEFORE it is sent, with its stop: whether the answer is lost or the process dies here,
        # the BUY is looked for by its tag until it is found or proven absent.
        self.book.unknown_entry = {
            "paper_id": position.position_id, "instrument": position.instrument,
            "symbol": position.symbol, "lots": lots, "quantity": qty, "entry_limit": limit,
            "stop_trigger": trigger, "tag": tag, "at": self.clock().isoformat(), "reads": 0}
        self._save()
        if self.persist_failed:         # it could not be saved: no order the record cannot show
            self.book.unknown_entry = {}
            self._skip(position.position_id, "ENTRY_SKIPPED", reasons=[f"record not durable: {self.persist_failed}"])
            return
        try:
            order_id = self._place(position.instrument, "BUY", qty, "LIMIT", limit, 0.0, tag)
        except OrderUncertain:
            return                      # halted and reported by _place; stays saved as unknown
        except OrderError as error:
            self.book.unknown_entry = {}
            self._save()
            self._event("ENTRY_REJECTED", paper_id=position.position_id, error=str(error))
            self.notify("entry rejected", f"{position.symbol} BUY x{qty} @ {limit}: {error}")
            if "1154" in str(error) or "static" in str(error).lower():
                self.halt("STATIC_IP_REJECTED")
            return
        trade = LiveTrade(paper_id=position.position_id, instrument=position.instrument,
                          symbol=position.symbol, lots=lots, quantity=qty,
                          entry_order_id=order_id, entry_limit=limit, stop_trigger=trigger,
                          placed_at=self.clock().isoformat(), entry_cap=cap)
        trade.saw(order_id)
        self.book.trades.append(trade)
        self.book.unknown_entry = {}
        self._save()
        self._event("ENTRY_PLACED", paper_id=trade.paper_id, order_id=order_id, qty=qty, limit=limit,
                    signal_ask=planned, cap=cap, price_source="live" if fresh is not None else "signal")
        self.notify("BUY sent", f"{trade.symbol} BUY {lots} lot(s) x{qty} LIMIT {limit:.2f} (max {cap:.2f})\n"
                    f"Protective stop {trigger:.2f} (limit {stop_limit:.2f}) once filled.")

    def _resolve_unknown_entry(self) -> None:
        """Look for a BUY with an unknown outcome by its tag. Found: it becomes a pending trade and is
        settled now (cancelled if still open, stop placed on anything filled). Not found: kept until
        enough clean reads over enough time prove it absent. It is never sent again."""
        entry = self.book.unknown_entry
        try:
            rows = self.orders.order_book()
        except (OrderError, OrderUncertain):
            return
        row = next((r for r in rows if r.get("tag") == entry["tag"]
                    and r.get("transaction_type") == "BUY" and r.get("order_id")), None)
        if row is not None:
            order_id = str(row["order_id"])
            trade = LiveTrade(**{k: entry[k] for k in ("paper_id", "instrument", "symbol", "lots",
                                                      "quantity", "entry_limit", "stop_trigger")},
                              entry_order_id=order_id, placed_at=entry["at"])
            trade.saw(order_id)
            self.book.trades.append(trade)
            self.book.unknown_entry = {}
            self._save()
            self._event("ENTRY_FOUND", order_id=order_id, tag=entry["tag"])
            self.notify("BUY found at the exchange",
                        f"{trade.symbol}: the BUY with the unknown outcome is order {order_id}. It is cancelled "
                        "if still open; anything filled is managed with its stop from now on.")
            self._settle_entry(trade, force=True)
            return
        entry["reads"] = int(entry.get("reads", 0)) + 1
        waited = (self.clock() - datetime.fromisoformat(entry["at"])).total_seconds()
        if entry["reads"] >= UNKNOWN_ENTRY_READS and waited >= UNKNOWN_ENTRY_SECONDS:
            # The account held nothing before this BUY, so a holding now can only be the BUY itself.
            try:
                held = self.orders.positions().get(entry["instrument"], 0)
            except (OrderError, OrderUncertain):
                held = None
            if held == 0:
                self._event("ENTRY_NOT_AT_BROKER", tag=entry["tag"], reads=entry["reads"])
                self.book.unknown_entry = {}
            elif held:
                self._tell_unknown("BUY", entry["instrument"], entry["tag"])
        self._save()

    def _fresh_ask(self, instrument: str) -> float | None:
        """The live ask from the feed (None when missing or stale): never invented."""
        try:
            ask = self.quote_source(instrument, "BUY")
        except Exception:
            return None
        return float(ask) if ask is not None and ask > 0 else None

    def _reprice_entry(self, trade: LiveTrade) -> None:
        """Move a working entry up to the fresh ask, never above its cap. Every send
        counts as a reprice; a refused or unanswered one is settled by the next status read.
        rc-.41: the only entry MODIFY in production; it is never sent while
        LIVE_ENTRY_REPRICE_ENABLED is false (checked here as well as by the caller)."""
        if not self.cfg.entry_reprice_enabled:
            return
        ask = self._fresh_ask(trade.instrument)
        if ask is None or trade.entry_cap <= 0:
            return
        new = min(tick_up(ask), trade.entry_cap)
        if new <= trade.entry_limit:
            return
        trade.reprices += 1
        trade.priced_at = self.clock().isoformat()
        try:
            self.orders.modify(trade.entry_order_id, order_type="LIMIT", price=new, trigger_price=0.0)
        except (OrderError, OrderUncertain) as error:
            self._save()
            self._event("ENTRY_REPRICE_FAILED", order_id=trade.entry_order_id, price=new, error=str(error))
            return
        old, trade.entry_limit = trade.entry_limit, new
        self._save()
        self._event("ENTRY_REPRICED", order_id=trade.entry_order_id, old=old, limit=new, cap=trade.entry_cap)

    def _place(self, instrument, side, qty, order_type, price, trigger, tag) -> str:
        """Place once. A lost answer is resolved by the tag, never by sending again."""
        try:
            return self.orders.place(instrument_token=instrument, side=side, quantity=qty,
                                     order_type=order_type, price=price, trigger_price=trigger, tag=tag)
        except OrderUncertain as error:
            self._event("PLACE_UNCERTAIN", tag=tag, error=str(error))
            self.sleep(1.0)
            try:
                for row in self.orders.order_book():
                    if row.get("tag") == tag and row.get("transaction_type") == side:
                        return str(row.get("order_id"))
            except (OrderError, OrderUncertain):
                pass
            self.halt(f"ORDER_OUTCOME_UNKNOWN {side} {instrument} tag={tag}")
            self._tell_unknown(side, instrument, tag)
            raise

    def _tell_unknown(self, side: str, instrument: str, tag: str) -> None:
        """An outage can lose one reply after another: one email per side and contract at a time."""
        now, key = self.clock(), f"{side} {instrument}"
        told = self._unknown_told.get(key)
        if told is not None and (now - told).total_seconds() < UNKNOWN_NOTICE_SECONDS:
            return
        self._unknown_told[key] = now
        self.notify("ORDER OUTCOME UNKNOWN", f"{side} {instrument} (tag {tag}) may or may not be at the "
                    "exchange. Check the Upstox order book and positions now.")

    # -------------------------------------------------------------- polling

    def poll(self, moment: datetime, premium: float | None) -> None:
        """Advance pending orders and apply the day limits (executor thread)."""
        try:
            with self.lock:
                if self.book.unknown_entry:
                    self._resolve_unknown_entry()
                trade = self.open_trade()
                if trade is None:
                    return
                if premium is not None and premium > 0:
                    self._last_premium[trade.instrument] = premium
                if trade.state == PENDING_ENTRY:
                    self._settle_entry(trade)
                elif trade.state == OPEN and trade.exit_pending:
                    if trade.exit_keep > 0:
                        self._check_paper(trade, premium)   # a lost final exit widens it to all
                    self._work_exit(trade, premium)
                elif trade.state == OPEN:
                    if (trade.stop_unknown_tag and self._resolve_unknown_stop(trade)
                            and not trade.stop_order_id and not trade.exit_order_id):
                        self._place_stop(trade)         # proven absent: protect again
                    self._settle_exit(trade)
                    self._settle_stop(trade)
                    self._keep_protected(trade)
                    self._check_holding(trade)
                    if trade.state == OPEN:
                        self._check_paper(trade, premium)
                if trade.state != OPEN or self.book.done:
                    return              # the day's limit acts once; then stop + owner alert
                pnl = self.day_pnl(premium)
                if pnl <= -self.cfg.day_loss_limit:
                    self._finish_day(trade, f"DAY_LOSS_LIMIT reached ({pnl:,.0f})", premium)
                elif pnl >= self.cfg.day_profit_lock:
                    self._finish_day(trade, f"DAY_PROFIT_LOCK reached ({pnl:,.0f})", premium)
        except Exception as error:
            LOGGER.exception("Live poll failed")
            self.halt(f"POLL_ERROR: {type(error).__name__}: {error}")

    def _check_paper(self, trade: LiveTrade, premium: float | None) -> None:
        """U4: a live position the paper engine no longer holds has nobody to exit it."""
        try:
            alive = self.paper_open(trade.paper_id)
        except Exception:
            alive = None
        if alive is not False:
            self._orphan_since.pop(trade.paper_id, None)
            return
        now = self.clock()
        since = self._orphan_since.setdefault(trade.paper_id, now)
        if (now - since).total_seconds() < ORPHAN_GRACE_SECONDS:
            return                      # a paper exit may still be on its way
        self._event("PAPER_POSITION_GONE", paper_id=trade.paper_id, symbol=trade.symbol)
        self.notify("live position closed: no paper position",
                    f"{trade.symbol} x{trade.remaining}: the paper engine no longer holds it, "
                    "so the engine is closing the live position now.")
        self._exit(trade, trade.remaining, premium, "paper position gone")

    def _finish_day(self, trade: LiveTrade, reason: str, premium: float | None) -> None:
        self.book.done = reason
        self._save()
        self._event("DAY_DONE", reason=reason)
        self._exit(trade, trade.remaining, premium, reason)
        self.notify("day finished", f"{reason}. No more live trades today. Paper trading continues.")

    def _settle_entry(self, trade: LiveTrade, force: bool = False) -> None:
        try:
            status = self.orders.status(trade.entry_order_id)
        except (OrderError, OrderUncertain) as error:
            self._event("STATUS_UNKNOWN", order_id=trade.entry_order_id, error=type(error).__name__)
            return
        now = self.clock()
        waited = (now - datetime.fromisoformat(trade.placed_at)).total_seconds()
        if (self.cfg.entry_reprice_enabled and not status.terminal and not force
                and trade.reprices < ENTRY_MAX_REPRICES):
            since = (now - datetime.fromisoformat(trade.priced_at or trade.placed_at)).total_seconds()
            if since >= ENTRY_REPRICE_SECONDS:
                self._reprice_entry(trade)
        timeout = self.cfg.entry_timeout_seconds + trade.reprices * ENTRY_REPRICE_SECONDS
        if not status.terminal and (force or waited >= timeout):
            try:
                self.orders.cancel(trade.entry_order_id)
            except (OrderError, OrderUncertain):
                pass                    # it may have filled meanwhile: re-read below
            try:
                status = self._after_cancel(trade.entry_order_id)
            except (OrderError, OrderUncertain) as error:
                self.halt(f"ENTRY_STATE_UNKNOWN {trade.symbol}: {type(error).__name__}")
                return
            if not status.terminal:
                self.halt(f"ENTRY_CANCEL_UNCONFIRMED {trade.symbol} ({status.status})")
                return
        if not status.terminal:
            return
        if status.filled_quantity <= 0:
            trade.state = NOT_FILLED
            trade.note = status.message or status.status
            trade.closed_at = self.clock().isoformat()
            self._save()
            self._event("ENTRY_NOT_FILLED", order_id=trade.entry_order_id, status=status.status,
                        message=status.message)
            self.notify("BUY not filled", f"{trade.symbol}: {status.status} {status.message}".strip())
            return
        trade.filled = status.filled_quantity
        trade.remaining = status.filled_quantity
        trade.entry_price = status.average_price
        if not trade.entry_price > 0:
            # A fill reported before its price: the limit is the most it can have cost. A zero here
            # would read as a huge profit and trip the day's profit lock.
            trade.entry_price = trade.entry_limit
            self._event("ENTRY_PRICE_ASSUMED", order_id=trade.entry_order_id, price=trade.entry_limit)
        trade.charges += order_charges(trade.entry_price, trade.filled, BUY, self.settings)
        trade.state = OPEN
        self._save()
        self._event("ENTRY_FILLED", order_id=trade.entry_order_id, qty=trade.filled,
                    price=trade.entry_price)
        self._place_stop(trade)
        self.notify("BUY filled", f"{trade.symbol} x{trade.filled} @ {trade.entry_price:.2f}\n"
                    f"Stop order: {'placed at ' + format(trade.stop_trigger, '.2f') if trade.stop_order_id else 'FAILED - check Upstox'}")

    def _after_cancel(self, order_id: str) -> OrderStatus:
        """Status after a cancel was asked for, giving a slow cancel (or fill) a moment to finish.
        Raises only when the last look failed too."""
        for wait in CANCEL_WAITS:
            self.sleep(wait)
            try:
                status = self.orders.status(order_id)
            except (OrderError, OrderUncertain):
                if wait == CANCEL_WAITS[-1]:
                    raise
                continue
            if status.terminal:
                break
        return status

    def _place_stop(self, trade: LiveTrade) -> None:
        if trade.stop_unknown_tag:
            return                      # an earlier stop may be at the exchange: resolved first
        trigger = trade.stop_trigger
        limit = tick_down(trigger * (1 - self.cfg.stop_limit_buffer_percent / 100))
        trade.stop_count += 1
        tag = f"stop{trade.stop_count}-{trade.paper_id}"[:40]
        # Saved before it is sent: after a crash here it is looked for, never sent a second time.
        trade.stop_unknown_tag, trade.stop_unknown_checks = tag, 0
        trade.stop_unknown_at = self.clock().isoformat()
        self._save()
        try:
            trade.stop_order_id = self._place(trade.instrument, "SELL", trade.remaining, "SL",
                                              limit, trigger, tag)
            trade.stop_unknown_tag = ""
            trade.saw(trade.stop_order_id)
            trade.stop_seen, trade.stop_value = 0, 0.0
            self._event("STOP_PLACED", order_id=trade.stop_order_id, qty=trade.remaining,
                        trigger=trigger, limit=limit)
        except (OrderError, OrderUncertain) as error:
            trade.stop_order_id, trade.stop_seen, trade.stop_value = "", 0, 0.0
            if isinstance(error, OrderUncertain):
                # It may be working: no other stop or sell until it is found or proven absent.
                trade.stop_unknown_at = self.clock().isoformat()
            else:
                trade.stop_unknown_tag = ""
            self._event("STOP_FAILED", error=str(error))
            self.halt(f"NO_EXCHANGE_STOP {trade.symbol}: {error}")
            self._stop_failed(trade)
            self._tell_no_stop(trade, "has no stop order at the exchange")
        self._save()

    def _tell_no_stop(self, trade: LiveTrade, what: str) -> None:
        """Once per episode, not on every retry."""
        if trade.paper_id not in self._no_stop_told:
            self._no_stop_told.add(trade.paper_id)
            self.notify("NO EXCHANGE STOP", f"{trade.symbol} x{trade.remaining}: {what}. The engine still exits the "
                        "position and keeps trying to place the stop. Do not place a stop yourself beside it: both "
                        "could fill and leave you short. To take over, close the position in the Upstox app.")

    def _stop_failed(self, trade: LiveTrade) -> int:
        """Count one more failure in a row and set when the next attempt is allowed."""
        earlier = self._stop_failures.get(trade.paper_id)
        if earlier and (self.clock() - earlier[1]).total_seconds() >= STOP_EPISODE_SECONDS:
            earlier = None
            self._no_stop_told.discard(trade.paper_id)
        failures = (earlier[0] if earlier else 0) + 1
        delay = min(2.0 ** min(failures, 5), EXIT_RETRY_MAX_SECONDS)
        self._stop_failures[trade.paper_id] = [failures, self.clock() + timedelta(seconds=delay)]
        return failures

    def _keep_protected(self, trade: LiveTrade) -> None:
        """An open position with no exchange stop gets one again, with a bounded back-off."""
        if trade.state != OPEN or trade.stop_order_id or trade.exit_order_id or trade.stop_unknown_tag \
                or trade.exit_pending or trade.remaining <= 0:
            return
        failed = self._stop_failures.get(trade.paper_id)
        if failed is not None and self.clock() < failed[1]:
            return
        if not self._check_holding(trade, now=True):
            self._place_stop(trade)

    def _net_in_order_book(self, trade: LiveTrade) -> int | None:
        """Units of this contract held according to today's order book: every filled BUY less every
        filled SELL, the owner's own orders included. A second witness beside the positions feed,
        which can be late. None when it cannot be read or does not show this trade's BUY in full."""
        try:
            rows = self.orders.order_book()
        except (OrderError, OrderUncertain):
            self.sleep(0.5)             # once more: an exit is sized from this
            try:
                rows = self.orders.order_book()
            except (OrderError, OrderUncertain):
                return None
        net, complete = 0, False
        for row in rows:
            if row.get("instrument_token") != trade.instrument or str(row.get("product") or "I").upper() != "I":
                continue
            try:
                filled = int(row.get("filled_quantity") or 0)
            except (TypeError, ValueError):
                return None
            complete = complete or (row.get("order_id") == trade.entry_order_id and filled >= trade.filled)
            net += filled if row.get("transaction_type") == "BUY" else -filled
        return net if complete else None

    def _check_holding(self, trade: LiveTrade, now: bool = False) -> bool:
        """The owner may close or cut the position in the Upstox app. The engine's stop would then sell
        what is no longer held, so the exit is worked at once: it cancels the stop first and never
        sells more than the broker holds. Acts only when the order book shows the same smaller holding;
        a positions feed that is merely late or empty changes nothing. True = exit started."""
        if self.dry or trade.state != OPEN or trade.exit_pending:
            return False
        moment = self.clock()
        last = self._holding_checked.setdefault(trade.paper_id, moment)
        if not now and (moment - last).total_seconds() < HOLDING_CHECK_SECONDS:
            return False
        # Until the two reads below both succeed and agree, the next look is a third of the time away.
        self._holding_checked[trade.paper_id] = moment - timedelta(seconds=HOLDING_CHECK_SECONDS * 2 / 3)
        try:
            held = self.orders.positions().get(trade.instrument, 0)
        except (OrderError, OrderUncertain):
            return False
        if held >= trade.remaining:
            self._holding_checked[trade.paper_id] = moment
            return False
        if self._net_in_order_book(trade) != held:
            return False
        if self._end_stop(trade, cancel=False) == "unknown" or trade.state != OPEN or held >= trade.remaining:
            return False                # or it was the engine's own stop that filled
        self._event("CHANGED_OUTSIDE", symbol=trade.symbol, record=trade.remaining, broker=held)
        self.halt(f"CHANGED_OUTSIDE {trade.symbol}: record {trade.remaining}, broker {held}")
        self._exit(trade, trade.remaining, None, "position changed outside the engine")
        return True

    def _settle_stop(self, trade: LiveTrade) -> None:
        """The exchange stop may have filled on its own."""
        if not trade.stop_order_id:
            return
        try:
            status = self.orders.status(trade.stop_order_id)
        except (OrderError, OrderUncertain):
            return
        booked = self._book_stop(trade, status)
        if status.filled_quantity > 0:
            self._stop_failures.pop(trade.paper_id, None)
        if trade.stop_seen > 0 and status.terminal:
            trade.stop_order_id, trade.stop_seen, trade.stop_value = "", 0, 0.0
            if trade.state == OPEN and trade.remaining > 0 and not trade.exit_order_id:
                self._place_stop(trade)         # partly filled, then ended: protect the rest
            self._save()
        elif status.status in (CANCELLED, REJECTED) and trade.remaining:
            self._event("STOP_LOST", order_id=trade.stop_order_id, status=status.status,
                        message=status.message)
            trade.stop_order_id, trade.stop_seen, trade.stop_value = "", 0, 0.0
            failures = self._stop_failed(trade)
            if failures == 1:
                if not self._check_holding(trade, now=True):
                    self._place_stop(trade)     # replaced at once; repeated losses back off
            elif failures >= STOP_FAILURES_TO_HALT:
                self.halt(f"NO_EXCHANGE_STOP {trade.symbol}: stop ended {failures} times in a row")
                self._tell_no_stop(trade, "the exchange keeps ending the stop order "
                                   + f"({status.status} {status.message}".rstrip() + ")")
            self._save()
        elif booked:
            self._save()

    def _book_stop(self, trade: LiveTrade, status: OrderStatus) -> bool:
        """Book only the stop's fills not booked before (its quantity is cumulative)."""
        new = status.filled_quantity - trade.stop_seen
        if new <= 0:
            return False
        price, trade.stop_value = self._sale_price(trade, status, new, trade.stop_value)
        self._record_sale(trade, new, price, "exchange stop")
        trade.stop_seen = status.filled_quantity
        return True

    def _sale_price(self, trade: LiveTrade, status: OrderStatus, new: int, booked: float) -> tuple[float, float]:
        """`fill_price`, except when a fill is reported before its price. Rs 0 would book the whole premium
        as lost and could end the day, so the last known price stands in; what was booked is returned,
        so later fills of the same order correct it."""
        if status.average_price > 0:
            return fill_price(status, new, booked)
        price = self._last_premium.get(trade.instrument) or trade.stop_trigger
        self._event("SALE_PRICE_ASSUMED", order_id=status.order_id, qty=new, price=price)
        return price, booked + new * price

    def _record_sale(self, trade: LiveTrade, qty: int, price: float, how: str) -> None:
        qty = min(qty, trade.remaining)
        trade.sold += qty
        trade.sold_value += qty * price
        trade.remaining -= qty
        trade.charges += order_charges(price, qty, SELL, self.settings)
        self._event("SOLD", symbol=trade.symbol, qty=qty, price=price, how=how)
        if trade.remaining <= 0:
            trade.state = CLOSED
            trade.closed_at = self.clock().isoformat()
            self.notify("position closed", f"{trade.symbol} sold x{qty} @ {price:.2f} ({how})\n"
                        f"Trade P&L Rs {trade.realised():,.2f} | day P&L Rs {self.day_pnl():,.2f}")

    # ------------------------------------------------------------------ exit

    def _paper_exit(self, event: PaperEvent) -> None:
        """Paper position closed (fraction None) or partly closed."""
        trade = next((t for t in self.book.trades if t.paper_id == event.position_id
                      and t.state in (PENDING_ENTRY, OPEN)), None)
        if trade is None:
            return
        premium = event.exit_premium if event.fraction is None else None
        premium = premium or (event.bid if event.bid and event.bid > 0 else None)
        if trade.state == PENDING_ENTRY:
            self._settle_entry(trade, force=True)
            if trade.state != OPEN:
                return
        if event.fraction is None:
            qty = trade.remaining
        else:
            lot_size = trade.quantity // max(trade.lots, 1)
            qty = int(trade.remaining * event.fraction) // lot_size * lot_size
            if qty <= 0 or qty >= trade.remaining:
                return                  # whole lots only; the rest follows the final exit
        self._exit(trade, qty, premium, "paper exit" if event.fraction is None else "paper partial")

    def _settle_exit(self, trade: LiveTrade, protect: bool = True) -> None:
        """Book fills of a remembered exit order; forget it only once it is terminal."""
        if not trade.exit_order_id:
            return
        try:
            status = self.orders.status(trade.exit_order_id)
        except (OrderError, OrderUncertain):
            return
        new = status.filled_quantity - trade.exit_seen
        if new > 0:
            price, trade.exit_value = self._sale_price(trade, status, new, trade.exit_value)
            self._record_sale(trade, new, price, "late exit fill")
            trade.exit_seen = status.filled_quantity
        if status.terminal:
            self._event("EXIT_SETTLED", order_id=trade.exit_order_id, status=status.status)
            trade.exit_order_id, trade.exit_seen, trade.exit_value = "", 0, 0.0
            if protect and trade.state == OPEN and trade.remaining > 0 and not trade.stop_order_id:
                self._place_stop(trade)
        self._save()

    def _exit(self, trade: LiveTrade, qty: int, premium: float | None, reason: str) -> None:
        """Record the wish to sell `qty` (saved), then work it. Later polls keep
        working it until done, so no single failure can drop an exit (U1/U2)."""
        keep = max(trade.remaining - qty, 0)
        if premium is not None and premium > 0:
            self._last_premium[trade.instrument] = premium   # retries price from it, not MARKET
        if trade.exit_pending:
            keep = min(keep, trade.exit_keep)   # a later, larger exit widens the intent
        else:
            trade.exit_attempts, trade.exit_retry_at = 0, ""
        trade.exit_pending, trade.exit_keep, trade.exit_reason = True, keep, reason
        self._save()
        self._event("EXIT_WANTED", symbol=trade.symbol, keep=keep, reason=reason)
        self._work_exit(trade, premium)

    def _work_exit(self, trade: LiveTrade, premium: float | None) -> None:
        """One idempotent step towards the saved exit. Safe to call on every poll."""
        if not trade.exit_pending:
            return
        if trade.state != OPEN or trade.remaining <= trade.exit_keep:
            self._exit_done(trade)
            return
        # 1. A sell already at the exchange: book it, keep cancelling it if stuck, never add another.
        if trade.exit_order_id:
            self._settle_exit(trade, protect=False)
            if trade.exit_order_id:
                try:
                    self.orders.cancel(trade.exit_order_id)
                except (OrderError, OrderUncertain):
                    pass
                return
            if trade.state != OPEN or trade.remaining <= trade.exit_keep:
                self._exit_done(trade)
                return
        # 2. A sell whose outcome is unknown: found by its tag, or proven absent, before any other.
        if trade.exit_unknown_tag and not self._resolve_unknown_exit(trade):
            return
        if trade.stop_unknown_tag and not self._resolve_unknown_stop(trade):
            return                      # a stop that may be working: never sell beside it
        if trade.exit_order_id:
            return                      # it was at the exchange after all: step 1 next poll
        if trade.exit_retry_at and self.clock() < datetime.fromisoformat(trade.exit_retry_at):
            return
        # 3. The broker holding, read BEFORE the stop is touched: unreachable broker = stop stays.
        try:
            held = self.orders.positions().get(trade.instrument, 0)
        except (OrderError, OrderUncertain) as error:
            self._exit_failed(trade, f"broker positions unreadable: {error}")
            return
        net = None
        if held > 0:
            # Positions can still show what the owner has just sold in the app: the lower of the two
            # counts. An unreadable order book never holds an exit up.
            net = self._net_in_order_book(trade)
            held = held if net is None else min(held, net)
            if net is not None and net < trade.remaining:
                trade.exit_keep = 0     # part of it is gone already: nothing certain is left to keep
        if held <= 0:
            self._broker_flat(trade, premium)
            return
        trade.flat_reads, trade.flat_since = 0, ""
        # 4. The exchange stop must be gone (or filled) before a sell: never two sellers.
        if trade.stop_order_id:
            stop_id = trade.stop_order_id
            ended = self._end_stop(trade)
            if ended == "unknown":
                self.halt(f"STOP_STATE_UNKNOWN {trade.symbol}")
                self._exit_failed(trade, f"stop {stop_id} state unknown")
                return
            if ended == "working":
                self._exit_failed(trade, f"stop {stop_id} still working")
                return
            if trade.state != OPEN or trade.remaining <= trade.exit_keep:
                self._exit_done(trade)
                return
        # Every engine sell has ended and is booked now, so what is still missing was sold by the owner.
        # Taken off the record here, or a later stop or sell would be sized for units long gone.
        if net is not None and net < trade.remaining:
            net = self._net_in_order_book(trade)
            if net is not None and 0 < net < trade.remaining:
                self._write_off(trade, trade.remaining - net)
        # 5. Sell, never more than the broker holds.
        qty, before = min(trade.remaining - trade.exit_keep, held), trade.remaining
        try:
            working = self._sell(trade, qty, premium, trade.exit_reason)
        except OrderUncertain:          # its tag was saved before it was sent
            trade.exit_unknown_checks, trade.exit_unknown_at = 0, self.clock().isoformat()
            self._exit_failed(trade, "sell outcome unknown; checking the order book")
            return
        if working:
            self._save()
            return                      # a stuck sell is worked by step 1
        if trade.state != OPEN or trade.remaining <= trade.exit_keep:
            self._exit_done(trade)
            return
        # No new stop once everything the broker held is sold: it would have nothing behind it.
        self._exit_failed(trade, f"x{trade.remaining - trade.exit_keep} not sold",
                          protect=held > before - trade.remaining)

    def _end_stop(self, trade: LiveTrade, cancel: bool = True) -> str:
        """Cancel the exchange stop and confirm from its status that it has ended,
        booking only fills not booked before. "gone" (nothing working; id cleared),
        "working" or "unknown" (id kept: it may still execute)."""
        if not trade.stop_order_id:
            return "gone"
        stop_id = trade.stop_order_id
        if cancel:
            try:
                self.orders.cancel(stop_id)
            except (OrderError, OrderUncertain):
                pass                            # it may have filled: the status decides
        try:
            stop = self._after_cancel(stop_id) if cancel else self.orders.status(stop_id)
        except (OrderError, OrderUncertain):
            return "unknown"
        self._book_stop(trade, stop)
        if not stop.terminal:
            self._save()
            return "working"
        trade.stop_order_id, trade.stop_seen, trade.stop_value = "", 0, 0.0
        self._save()
        return "gone"

    def _resolve_unknown_stop(self, trade: LiveTrade) -> bool:
        """True once a stop with an unknown outcome is found (adopted) or proven absent."""
        if not trade.stop_unknown_tag:
            return True
        try:
            rows = self.orders.order_book()
        except (OrderError, OrderUncertain):
            return False
        for row in rows:
            if row.get("tag") == trade.stop_unknown_tag and row.get("transaction_type") == "SELL":
                trade.stop_order_id, trade.stop_seen, trade.stop_value = str(row.get("order_id")), 0, 0.0
                trade.saw(trade.stop_order_id)
                self._event("STOP_FOUND", order_id=trade.stop_order_id, tag=trade.stop_unknown_tag)
                trade.stop_unknown_tag, trade.stop_unknown_checks = "", 0
                self._save()
                return True
        trade.stop_unknown_checks += 1
        if trade.stop_unknown_checks < EXIT_UNKNOWN_CHECKS or self._too_soon(trade.stop_unknown_at):
            self._save()
            return False
        self._event("STOP_NOT_AT_BROKER", tag=trade.stop_unknown_tag)
        trade.stop_unknown_tag, trade.stop_unknown_checks = "", 0
        self._save()
        return True

    def _too_soon(self, since: str) -> bool:
        """True while an order sent at `since` may simply not be in the order book yet."""
        return bool(since) and (self.clock() - datetime.fromisoformat(since)).total_seconds() < OUTCOME_UNKNOWN_SECONDS

    def _resolve_unknown_exit(self, trade: LiveTrade) -> bool:
        """True once the unknown sell is found (adopted) or proven absent."""
        try:
            rows = self.orders.order_book()
        except (OrderError, OrderUncertain):
            return False
        for row in rows:
            if row.get("tag") == trade.exit_unknown_tag and row.get("transaction_type") == "SELL":
                trade.exit_order_id, trade.exit_seen, trade.exit_value = str(row.get("order_id")), 0, 0.0
                trade.saw(trade.exit_order_id)
                self._event("EXIT_FOUND", order_id=trade.exit_order_id, tag=trade.exit_unknown_tag)
                trade.exit_unknown_tag, trade.exit_unknown_checks = "", 0
                self._save()
                return True
        trade.exit_unknown_checks += 1
        if trade.exit_unknown_checks < EXIT_UNKNOWN_CHECKS or self._too_soon(trade.exit_unknown_at):
            self._save()
            return False
        self._event("EXIT_NOT_AT_BROKER", tag=trade.exit_unknown_tag)
        trade.exit_unknown_tag, trade.exit_unknown_checks = "", 0
        trade.exit_retry_at = ""        # proven absent: sell again now
        self._save()
        return True

    def _broker_flat(self, trade: LiveTrade, premium: float | None) -> None:
        """The broker shows no holding while the record does. The stop stays in place until the order
        book agrees, or until that is seen on several reads over a while (positions can show a fresh
        fill late); then the record is closed, never sold again."""
        self._end_stop(trade, cancel=False)   # a filled exchange stop explains it, at its real price
        if trade.state != OPEN:
            self._exit_done(trade)
            return
        trade.flat_reads += 1
        trade.flat_since = trade.flat_since or self.clock().isoformat()
        lasted = (self.clock() - datetime.fromisoformat(trade.flat_since)).total_seconds()
        if ((trade.flat_reads < FLAT_READS_TO_CLOSE or lasted < FLAT_UNEXPLAINED_SECONDS)
                and self._net_in_order_book(trade) != 0):
            self._exit_failed(trade, "broker shows no holding", protect=False)
            return
        if trade.stop_order_id:         # nothing to protect: a stop now could sell short
            ended = self._end_stop(trade)
            if trade.state != OPEN:
                self._exit_done(trade)
                return
            if ended != "gone":         # never forget a stop that may still execute
                self._exit_failed(trade, "stop cancel not confirmed while the broker shows flat",
                                  protect=False)
                trade.exit_retry_at = ""        # a stop with nothing behind it: every poll, no back-off
                self._save()
                return
        # The broker proves the quantity, not the price: no sale is invented. The record
        # closes with unknown proceeds, and new entries stay stopped (day P&L incomplete).
        unpriced = trade.remaining
        trade.remaining, trade.state = 0, CLOSED
        trade.closed_at = self.clock().isoformat()
        trade.note = f"BROKER_FLAT: x{unpriced} closed outside the engine; proceeds unknown"
        self._event("CLOSED_UNPRICED", symbol=trade.symbol, qty=unpriced,
                    how="broker shows flat; proceeds unknown")
        self.halt(f"BROKER_FLAT {trade.symbol}: closed outside the engine; day P&L incomplete")
        self.notify("position closed outside the engine",
                    f"{trade.symbol} x{unpriced}: the broker shows no holding. The record is closed without "
                    "a price (check the Upstox trade book); no more live entries today.")
        self._exit_done(trade)

    def _write_off(self, trade: LiveTrade, units: int) -> None:
        """Units the owner sold in the app: gone from the record, at a price the record does not have."""
        trade.remaining -= units
        trade.note = f"BROKER_FLAT: x{units} closed outside the engine; proceeds unknown"
        self._event("SOLD_OUTSIDE", symbol=trade.symbol, qty=units)
        self.halt(f"BROKER_FLAT {trade.symbol}: x{units} closed outside the engine; day P&L incomplete")
        self._save()

    def _exit_failed(self, trade: LiveTrade, why: str, protect: bool = True) -> None:
        """Schedule the next attempt; between attempts the exchange stop is put back."""
        trade.exit_attempts += 1
        delay = min(2.0 ** min(trade.exit_attempts, 5), EXIT_RETRY_MAX_SECONDS)   # bounded: never overflows
        trade.exit_retry_at = (self.clock() + timedelta(seconds=delay)).isoformat()
        self._event("EXIT_RETRY", symbol=trade.symbol, why=why, attempt=trade.exit_attempts,
                    retry_in=delay)
        if (protect and trade.state == OPEN and trade.remaining > 0 and not trade.stop_order_id
                and not trade.exit_order_id and not trade.exit_unknown_tag):
            self._place_stop(trade)
        if trade.exit_attempts == 1:
            self.halt(f"EXIT_NOT_FILLED {trade.symbol}: {why}")
            self.notify("EXIT NOT FILLED", f"{trade.symbol} x{trade.remaining}: {why}. The engine keeps "
                        f"retrying automatically (every {EXIT_RETRY_MAX_SECONDS:.0f} s at most)"
                        f"{'; the exchange stop is in place meanwhile' if trade.stop_order_id else ''}. "
                        "You can also close it in the Upstox app.")
        self._save()

    def _exit_done(self, trade: LiveTrade) -> None:
        if trade.exit_attempts:
            self._event("EXIT_DONE", symbol=trade.symbol, attempts=trade.exit_attempts,
                        remaining=trade.remaining)
        trade.exit_pending, trade.exit_keep, trade.exit_reason = False, 0, ""
        trade.exit_attempts, trade.exit_retry_at = 0, ""
        trade.flat_reads, trade.flat_since = 0, ""
        trade.exit_unknown_tag, trade.exit_unknown_checks = "", 0
        if trade.state == OPEN and trade.remaining > 0 and not trade.stop_order_id and not trade.exit_order_id:
            self._place_stop(trade)             # partial exit: protect the rest
        self._save()

    def _sell(self, trade: LiveTrade, qty: int, premium: float | None, reason: str) -> bool:
        """SELL qty; True when an exit order may still be working at the exchange.
        Raises OrderUncertain when a sell's outcome is unknown (its tag is kept)."""
        price = premium if premium and premium > 0 else self._last_premium.get(trade.instrument)
        # Each retry starts lower (x0.9 per earlier attempt, three at most) so it fills. Without a fresh
        # quote the option may have fallen much further than that, so the steps go on to about a third
        # and start again (a limit too far below the market is refused by the exchange).
        fresh = premium is not None and premium > 0
        steps = min(trade.exit_attempts, 3) if fresh else trade.exit_attempts % 11
        first = (tick_down(price * (1 - self.cfg.exit_limit_buffer_percent / 100)
                           * 0.9 ** steps) if price else None)
        attempts = [first, tick_down(first * 0.9)] if first else [None]
        for number, limit in enumerate(attempts, 1):
            order_type = "LIMIT" if limit else "MARKET"
            # A tag per submission, never reused for this trade: an unknown outcome is looked
            # up by it and can never be confused with an earlier sell.
            trade.sell_count += 1
            tag = f"exit{trade.sell_count}-{trade.paper_id}"[:40]
            # Saved before it is sent: after a crash here it is looked for, never sent a second time.
            trade.exit_unknown_tag, trade.exit_unknown_checks = tag, 0
            trade.exit_unknown_at = self.clock().isoformat()
            self._save()
            try:
                order_id = self._place(trade.instrument, "SELL", qty, order_type, limit or 0.0, 0.0, tag)
                trade.exit_unknown_tag = ""
                trade.saw(order_id)
            except OrderError as error:         # refused: nothing is working at the exchange
                trade.exit_unknown_tag = ""
                self._event("EXIT_REJECTED", qty=qty, limit=limit, error=str(error))
                continue
            self._event("EXIT_PLACED", order_id=order_id, qty=qty, limit=limit, reason=reason)
            status = self._wait(order_id)
            seen, seen_value = 0, 0.0
            if status is not None and status.filled_quantity:
                seen = status.filled_quantity
                price, seen_value = self._sale_price(trade, status, seen, 0.0)
                self._record_sale(trade, seen, price, reason)
                qty -= seen
            if status is not None and status.terminal and qty <= 0:
                break
            if status is None or not status.terminal:
                try:
                    self.orders.cancel(order_id)
                except (OrderError, OrderUncertain):
                    pass
                try:
                    final = self._after_cancel(order_id)
                except (OrderError, OrderUncertain) as error:
                    # It may still be working: remember it so no second seller is sent.
                    trade.exit_order_id, trade.exit_seen, trade.exit_value = order_id, seen, seen_value
                    self.halt(f"EXIT_STATE_UNKNOWN {trade.symbol} {order_id}: {error}")
                    return True
                extra = final.filled_quantity - seen
                if extra > 0:
                    price, seen_value = self._sale_price(trade, final, extra, seen_value)
                    self._record_sale(trade, extra, price, reason)
                    qty -= extra
                if not final.terminal:
                    trade.exit_order_id, trade.exit_seen = order_id, final.filled_quantity
                    trade.exit_value = seen_value
                    self.halt(f"EXIT_ORDER_STUCK {trade.symbol} {order_id}")
                    self.notify("EXIT NOT FILLED", f"{trade.symbol}: exit order {order_id} is stuck. The engine "
                                "keeps cancelling it and sells again once it ends. You can also close it "
                                "in the Upstox app.")
                    return True
            if qty <= 0:
                break
        return False

    def _wait(self, order_id: str) -> OrderStatus | None:
        status = None
        for _ in range(int(self.cfg.exit_timeout_seconds / 0.5) + 1):
            try:
                status = self.orders.status(order_id)
            except (OrderError, OrderUncertain):
                status = None
            if status is not None and status.terminal:
                return status
            self.sleep(0.5)
        return status


def build(settings: Settings, notify, day: date) -> LiveExecutor:
    """The only constructor the runner uses. PAPER_MODE is the single switch:
    true -> dry run (no order ever leaves), false -> real orders."""
    if settings.live.paper_mode:
        dry = DryRunOrders(UpstoxOrderClient(settings),
                           settings.storage.data_path() / day.isoformat() / "dry_orders.json")
        executor = LiveExecutor(settings, dry, notify, day, dry=True)
        dry.quote = lambda instrument, side: executor.quote_source(instrument, side)
        return executor
    return LiveExecutor(settings, UpstoxOrderClient(settings), notify, day)
