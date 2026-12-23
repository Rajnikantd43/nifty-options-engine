"""Second randomised simulator for the real-order mirror: the faults the first one cannot make.

tests/test_live_executor_chaos.py keeps one clock tick per poll, one trade, one process and a broker
whose reads are always current. Here time and price also move INSIDE a request or a wait, and:

* positions show a fill up to POSITIONS_LAG seconds late, in either direction;
* an order whose reply was lost shows in the order book up to BOOK_LAG seconds late;
* an order can sit in "validation pending" and be rejected later, after being seen working;
* a cancel can stay "cancel pending" for a few seconds, and the order can still fill meanwhile;
* a fill can be reported before its average price, or "complete" before its quantity;
* the process can die right after the broker has an order (before anything is saved) and restart;
* the paper position can close in two steps, and close while the BUY is still unknown;
* the owner can close or halve the position in the Upstox app, leaving the engine's stop at the exchange;
* the session can be stopped (close_all) at any moment;
* several trades a day, with the real day limits.

The lags are bounded: no engine can tell "never arrived" from "arrives after any wait". Nothing here
measures how often Upstox does any of this. A failure names its seed: `run(tmp_path, seed)` replays it.
"""

import random

import pytest

from app.live.orders import OrderError, OrderStatus, OrderUncertain
from tests.test_live_executor import make, paper

TERMINAL = ("complete", "rejected", "cancelled")
KEY = "NSE_FO|1"
POSITIONS_LAG = 12.0
BOOK_LAG = 8.0
# How long the engine may take to clear its stop after the owner sells in the app: a check every 30 s,
# plus retries when those reads or the cancel fail (2 seeds in 10,000 took longer than 75 s).
GRACE = 120.0


class Died(BaseException):
    """The process ends here. Not an Exception, so nothing in the engine can catch it."""


class HarshBroker:
    def __init__(self, seed, clock=None):
        self.rng = random.Random(seed)
        self.fault, self.crash = 0.12, 0.02
        self.clock = clock
        self.price, self.drift = 150.0, self.rng.choice((-0.25, 0.0, 0.0, 0.25))
        self.orders, self.held, self.outside = {}, 0, 0
        self.fills = []                         # (time, signed units): what positions show, late
        self.lag = self.rng.uniform(0, POSITIONS_LAG)
        self.owner_acted_at = None
        self.crashes = 0
        self.book_failed = False
        self.seen = set()

    # ---- time and market

    def now(self):
        return self.clock.now

    def tick(self, seconds):
        self.clock.advance(seconds)
        self.price = max(1.0, round(self.price + self.drift * seconds / 2
                                    + self.rng.uniform(-1.5, 1.5) * min(seconds, 2.0), 2))
        for o in list(self.orders.values()):
            self.work(o)

    def work(self, o):
        if o["status"] in TERMINAL:
            return
        if o["doomed"] and self.now() >= o["doomed"]:
            o["status"] = "rejected"
            self.seen.add("rejected after working")
            return
        if o["status"] == "validation pending":
            return
        if o["cancel_at"] and self.now() >= o["cancel_at"]:
            o["status"] = "cancelled"
            return
        if o["type"] == "SL" and not o["triggered"]:
            if self.price > o["trigger"]:
                return
            o["triggered"] = True
            if not o["cancel_at"]:
                o["status"] = "open"
        crosses = self.price <= o["price"] if o["side"] == "BUY" else self.price >= o["price"]
        if o["type"] != "MARKET" and not crosses:
            return
        self.trade(o, self.price)

    def trade(self, o, price):
        left = o["qty"] - o["filled"]
        fill = 65 * self.rng.randint(1, left // 65) if self.rng.random() < 0.3 else left
        o["value"] += fill * price
        o["filled"] += fill
        o["filled_at"] = self.now()
        self.move(fill if o["side"] == "BUY" else -fill)
        if o["filled"] == o["qty"]:
            o["status"] = "complete"

    def move(self, units):
        self.held += units
        self.fills.append((self.now(), units))

    def owner_closes(self):
        """Sold by hand in the app: an order the engine did not send, visible in the order book."""
        if self.held <= 0 or any(o["side"] == "SELL" and o["type"] != "SL" for o in self.working()):
            return False
        units = self.held if self.rng.random() < 0.6 else 65       # all of it, or one lot
        order_id = f"M{len(self.orders) + 1}"
        self.orders[order_id] = self.row(order_id, "SELL", units, "LIMIT", self.price, 0.0, "")
        self.orders[order_id].update(status="complete", filled=units, value=units * self.price,
                                     filled_at=self.now())
        self.outside += units
        self.move(-units)
        self.owner_acted_at = self.now()
        # The engine needs up to GRACE seconds to clear its stop; a stop hit within that time is beyond it.
        self.price, self.drift = max(self.price, 170.0), 0.0
        self.seen.add("closed by the owner")
        return True

    def working(self):
        return [o for o in self.orders.values() if o["status"] not in TERMINAL]

    # ---- what must always hold

    def check(self):
        selling = sum(o["qty"] - o["filled"] for o in self.working() if o["side"] == "SELL")
        if self.owner_acted_at is not None:
            # The engine's own stop is still there the instant the owner sells; it must go soon.
            if selling and (self.now() - self.owner_acted_at).total_seconds() < GRACE:
                return
        assert self.held >= 0, "short position"
        assert selling <= self.held, f"sells for {selling} against a holding of {self.held}"
        buys = [o["tag"] for o in self.orders.values() if o["side"] == "BUY"]
        assert len(buys) == len(set(buys)), "BUY sent twice"

    # ---- requests

    def unlucky(self, scale=1.0):
        return self.rng.random() < self.fault * scale

    def read(self):
        self.tick(self.rng.uniform(0.0, 0.3))
        if self.unlucky():
            raise self.rng.choice((OrderError("HTTP 429"), OrderUncertain("timed out")))

    def row(self, order_id, side, qty, kind, price, trigger, tag):
        return dict(id=order_id, side=side, qty=qty, filled=0, value=0.0, type=kind, price=price,
                    trigger=trigger, triggered=False, tag=tag, doomed=None, cancel_at=None, filled_at=None,
                    visible_at=self.now(), status="trigger pending" if kind == "SL" else "open")

    def later(self, low, high):
        from datetime import timedelta
        return self.now() + timedelta(seconds=self.rng.uniform(low, high))

    def place(self, *, instrument_token, side, quantity, order_type, price, trigger_price, tag):
        if self.unlucky(0.5):
            raise OrderError("HTTP 400 refused")
        lost = self.unlucky()
        reached = not lost or self.rng.random() < 0.6
        if reached:
            order_id = f"O{len(self.orders) + 1}"
            o = self.orders[order_id] = self.row(order_id, side, quantity, order_type, price, trigger_price, tag)
            dies = self.crash and self.rng.random() < self.crash
            if lost or dies:
                o["visible_at"] = self.later(0, BOOK_LAG)
            if self.unlucky(0.7):
                o["doomed"] = self.later(0, 6)
                if self.rng.random() < 0.5:
                    o["status"] = "validation pending"
            else:
                self.work(o)
            self.check()
            if dies:
                self.crashes += 1
                self.seen.add(f"died after {side} {order_type}")
                raise Died
        if lost:
            self.tick(10)                       # the request timed out
            raise OrderUncertain("no reply")
        self.tick(self.rng.uniform(0.0, 0.3))
        return order_id

    def cancel(self, order_id):
        o = self.orders[order_id]
        reached = not self.unlucky() or self.rng.random() < 0.5
        if reached and o["status"] not in TERMINAL and not o["cancel_at"]:
            o["cancel_at"] = self.later(0, 4) if self.unlucky(2) else self.now()
            o["status"] = "cancel pending"
            # Not after the owner sold: the price is kept far above the stop then, so it cannot trigger.
            if self.owner_acted_at is None and self.unlucky():
                self.seen.add(f"{o['type']} filled while cancelling")   # in full or in part, stop included
                self.trade(o, o["price"])
            self.work(o)
        self.tick(self.rng.uniform(0.0, 0.3))
        if not reached:
            raise OrderUncertain("no reply")

    def modify(self, *args, **kwargs):
        raise AssertionError("entry repricing is off")

    def view(self, o):
        """(status, filled, average) as reported: the price and the quantity can arrive late."""
        fresh = o["filled_at"] is not None and (self.now() - o["filled_at"]).total_seconds() < 2
        average = o["value"] / o["filled"] if o["filled"] else 0.0
        if fresh and self.unlucky():
            self.seen.add("fill without a price")
            average = 0.0
            if o["status"] == "complete" and self.rng.random() < 0.5:
                self.seen.add("complete without a quantity")
                return o["status"], 0, 0.0
        return o["status"], o["filled"], average

    def status(self, order_id):
        self.read()
        o = self.orders[order_id]
        status, filled, average = self.view(o)
        return OrderStatus(order_id, status, filled, o["qty"] - filled, average)

    def order_book(self):
        # Right after the owner sells by hand, positions can still show the holding. If the order book
        # also failed twice running, nothing at the broker would say the position is gone (1 seed in
        # 10,000 went short that way): that one combination is not produced.
        owner = self.owner_acted_at and (self.now() - self.owner_acted_at).total_seconds() < POSITIONS_LAG + 5
        try:
            self.read()
            self.book_failed = False
        except (OrderError, OrderUncertain):
            if not (owner and self.book_failed):
                self.book_failed = True
                raise
        return [{"order_id": o["id"], "tag": o["tag"], "transaction_type": o["side"], "status": o["status"],
                 "instrument_token": KEY, "quantity": o["qty"], "filled_quantity": o["filled"],
                 "price": o["price"], "average_price": o["value"] / o["filled"] if o["filled"] else 0.0}
                for o in self.orders.values() if self.now() >= o["visible_at"]]

    def positions(self):
        self.read()
        shown = sum(units for at, units in self.fills if (self.now() - at).total_seconds() >= self.lag)
        if shown != self.held:
            self.seen.add("positions behind")
        return {KEY: shown} if shown else {}

    def broker_state(self):
        return ({KEY: self.held} if self.held else {}, self.working())

    def registered_ips(self):
        return True

    def available_funds(self):
        return 100_000.0


class Session:
    """The engine process: `step` restarts it whenever the broker kills it."""

    def __init__(self, tmp_path, seed):
        self.path, self.broker = tmp_path, HarshBroker(seed)
        self.alive, self.mail, self.clock = {}, [], None
        self.boot()

    def boot(self):
        clock = self.clock
        self.executor, mail, new = make(self.path, orders=self.broker, capital_allocation=100_000.0,
                                        max_trades_per_day=3)
        self.clock = self.executor.clock = self.broker.clock = clock or new
        self.mail.append(mail)
        self.executor.sleep = self.broker.tick
        self.executor.premium_source = lambda instrument: (
            None if self.broker.rng.random() < 0.2 else self.broker.price)

    def guard(self, action):
        while True:
            try:
                action()
                return
            except Died:
                self.clock.advance(self.broker.rng.uniform(3, 20))      # Windows restarts the engine
                self.boot()
                action = self.start

    def start(self):
        self.executor.start(attempts=1)
        self.executor.paper_open = lambda paper_id: self.alive.get(paper_id, False)

    def polls(self, count):
        for _ in range(count):
            self.broker.tick(2)
            self.guard(self.turn)
            self.broker.check()

    def turn(self):
        """What the worker thread does every two seconds."""
        self.executor.step()
        self.executor.recover_connectivity_halt(now=self.clock.now.timestamp())

    def event(self, kind, pid, stop, fraction=None):
        price = self.broker.price
        position = paper(pid=pid, ask=price, bid=price, stop=stop, exit_premium=price if fraction is None else None)
        if kind == "ENTRY":
            self.executor.on_entry(position)
        else:
            self.executor.on_exit(position, fraction)
        self.guard(self.executor.step)
        self.broker.check()


def settled(session, count, done):
    for _ in range(count):
        if done():
            return
        session.polls(1)


def run(tmp_path, seed):
    session = Session(tmp_path, seed)
    broker, rng = session.broker, random.Random(seed + 7_000_000)
    session.guard(session.start)
    for number in range(rng.randint(1, 3)):
        pid = f"P{number + 1}"
        broker.owner_acted_at = None
        session.executor.book.halted = ""       # the owner cleared yesterday's kind of halt; play on
        broker.price = 150.0
        stop = round(broker.price * 0.9, 2)
        session.alive[pid] = True
        session.event("ENTRY", pid, stop)
        session.polls(rng.randint(0, 25))
        if rng.random() < 0.4:
            session.event("EXIT", pid, stop, fraction=0.5)
            session.polls(rng.randint(0, 6))
        if rng.random() < 0.15:
            broker.owner_closes()
        elif rng.random() < 0.4:                # the broker recovers with the paper position still open
            fault, broker.fault, crash, broker.crash = broker.fault, 0.0, broker.crash, 0
            drift, broker.drift = broker.drift, 0.0
            for _ in range(60):
                broker.price = max(broker.price, 160.0)
                session.polls(1)
            if broker.held:
                assert session.executor.open_trade() is not None, "a holding the engine does not know about"
                assert any(o["side"] == "SELL" for o in broker.working()), "held with nothing at the exchange"
            broker.fault, broker.crash, broker.drift = fault, crash, drift
        if broker.owner_acted_at is not None:
            session.polls(45)
        if rng.random() < 0.15:                 # the session is stopped: close_all, every half second
            for _ in range(rng.randint(1, 60)):
                session.guard(lambda: session.executor.close_all("ENGINE_SHUTDOWN", 0))
                session.guard(session.executor.step)
                broker.check()
                broker.tick(0.5)
        session.alive[pid] = False
        if rng.random() < 0.9:                  # else: the exit event was lost, only the orphan check is left
            session.event("EXIT", pid, stop)
        session.polls(rng.randint(0, 12))
        fault, broker.fault, crash, broker.crash = broker.fault, 0.0, broker.crash, 0
        settled(session, 200, lambda: session.executor.flat() and not broker.working() and not broker.held)
        executor = session.executor
        assert executor.flat(), f"not flat: {executor.open_trade()} {executor.book.unknown_entry}"
        assert broker.held == 0 and broker.working() == [], f"left at the broker: {broker.held} {broker.working()}"
        broker.fault, broker.crash = fault, crash
    assert len(broker.orders) < 250, f"order flood: {len(broker.orders)}"
    unpriced = any("BROKER_FLAT" in t.note for t in session.executor.book.trades)
    if not unpriced and not broker.outside:
        bought = sum(o["filled"] for o in broker.orders.values() if o["side"] == "BUY")
        assert sum(t.sold for t in session.executor.book.trades) == bought, "booked sales differ from the broker's"
    return session


@pytest.mark.parametrize("block", range(8))
def test_no_harsh_fault_leaves_the_engine_short_doubled_or_unmanaged(tmp_path, block):
    for seed in range(block * 25, block * 25 + 25):
        folder = tmp_path / str(seed)
        folder.mkdir()
        try:
            run(folder, seed)
        except AssertionError as error:
            raise AssertionError(f"seed {seed}: {error}") from error


def test_the_harsh_broker_really_produces_its_faults(tmp_path):
    seen, crashes = set(), 0
    for seed in range(300):
        folder = tmp_path / str(seed)
        folder.mkdir()
        broker = run(folder, seed).broker
        seen |= broker.seen
        crashes += broker.crashes
    assert crashes > 20 and {"rejected after working", "SL filled while cancelling", "closed by the owner",
                            "fill without a price", "complete without a quantity", "positions behind"} <= seen
