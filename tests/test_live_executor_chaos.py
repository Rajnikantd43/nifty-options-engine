"""Randomised broker faults against the real-order mirror. No network.

Each seed plays one full trade (entry, stop, exit) against a broker that loses replies, refuses
requests, rejects orders after accepting them, fills in parts and shows new orders late. The
scripted tests in test_live_executor.py check known incidents; this one looks for unknown ones by
asserting, after every step, what must hold whatever the broker does:

* the engine is never short, and its working sells never exceed what it holds;
* one paper entry never becomes two BUY orders;
* once the broker behaves again, an open position is protected by a stop, and a closed paper
  position leaves nothing held and nothing working at the exchange.

A failure names its seed: `run(tmp_path, seed)` replays it exactly.
"""

import random

import pytest

from app.live import executor as ex
from app.live.orders import OrderError, OrderStatus, OrderUncertain
from tests.test_live_executor import make, paper

TERMINAL = ("complete", "rejected", "cancelled")
KEY = "NSE_FO|1"


class ChaosBroker:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.fault = 0.25               # chance that any one request goes wrong
        self.price = 150.0
        self.orders, self.held, self.history = {}, 0, []

    # ---- market

    def move(self):
        self.price = max(1.0, round(self.price + self.rng.uniform(-3, 3), 2))
        for order in self.orders.values():
            self.work(order)

    def work(self, o):
        if o["status"] in TERMINAL:
            return
        if o["type"] == "SL" and not o["triggered"]:
            if self.price > o["trigger"]:
                return
            o.update(triggered=True, status="open")
        crosses = self.price <= o["price"] if o["side"] == "BUY" else self.price >= o["price"]
        if o["type"] != "MARKET" and not crosses:
            return
        left = o["qty"] - o["filled"]
        lots = left // 65
        fill = 65 * self.rng.randint(1, lots) if self.rng.random() < 0.3 else left
        o["value"] += fill * self.price
        o["filled"] += fill
        self.held += fill if o["side"] == "BUY" else -fill
        if o["filled"] == o["qty"]:
            o["status"] = "complete"

    def check(self):
        assert self.held >= 0, "short position"
        selling = sum(o["qty"] - o["filled"] for o in self.orders.values()
                      if o["side"] == "SELL" and o["status"] not in TERMINAL)
        assert selling <= self.held, f"sells for {selling} against a holding of {self.held}"
        assert sum(o["side"] == "BUY" for o in self.orders.values()) <= 1, "BUY sent twice"

    # ---- requests

    def unlucky(self, scale=1.0):
        return self.rng.random() < self.fault * scale

    def read(self):
        if self.unlucky():
            raise self.rng.choice((OrderError("HTTP 429"), OrderUncertain("timed out")))

    def place(self, *, instrument_token, side, quantity, order_type, price, trigger_price, tag):
        if self.unlucky(0.5):
            raise OrderError("HTTP 400 refused")
        reached = lost = False
        if self.unlucky():
            lost, reached = True, self.rng.random() < 0.6
        if reached or not lost:
            order_id = f"O{len(self.orders) + 1}"
            o = self.orders[order_id] = dict(
                id=order_id, side=side, qty=quantity, filled=0, value=0.0, type=order_type, price=price,
                trigger=trigger_price, triggered=False, tag=tag,
                hidden=1 if lost and self.rng.random() < 0.5 else 0,
                status="trigger pending" if order_type == "SL" else "open")
            self.history.append(("place", order_id, side, order_type, quantity))
            if self.unlucky(0.5):
                o["status"] = "rejected"            # accepted by the API, then refused by the exchange
            else:
                self.work(o)
            self.check()
        if lost:
            raise OrderUncertain("no reply")
        return order_id

    def cancel(self, order_id):
        o = self.orders[order_id]
        reached = True
        if self.unlucky():
            reached = self.rng.random() < 0.5
        if reached and o["status"] not in TERMINAL:
            if self.unlucky():
                self.work(o)                        # fills while being cancelled
            if o["status"] not in TERMINAL:
                o["status"] = "cancelled"
        if not reached:
            raise OrderUncertain("no reply")

    def modify(self, *args, **kwargs):
        raise AssertionError("entry repricing is off")

    def status(self, order_id):
        self.read()
        o = self.orders[order_id]
        return OrderStatus(order_id, o["status"], o["filled"], o["qty"] - o["filled"],
                           o["value"] / o["filled"] if o["filled"] else 0.0)

    def order_book(self):
        self.read()
        rows = []
        for o in self.orders.values():
            if o["hidden"]:
                o["hidden"] -= 1
                continue
            rows.append({"order_id": o["id"], "tag": o["tag"], "transaction_type": o["side"],
                         "status": o["status"], "instrument_token": KEY, "quantity": o["qty"],
                         "filled_quantity": o["filled"], "price": o["price"],
                         "average_price": o["value"] / o["filled"] if o["filled"] else 0.0})
        return rows

    def positions(self):
        self.read()
        return {KEY: self.held} if self.held else {}

    def broker_state(self):
        return ({KEY: self.held} if self.held else {}, self.working())

    def working(self):
        return [o for o in self.orders.values() if o["status"] not in TERMINAL]

    def registered_ips(self):
        return True

    def available_funds(self):
        return 100_000.0


def run(tmp_path, seed):
    broker = ChaosBroker(seed)
    rng = random.Random(seed + 1_000_000)
    executor, _, clock = make(tmp_path, orders=broker, capital_allocation=100_000.0, day_loss_limit=50_000.0,
                              day_profit_lock=50_000.0)
    alive = [True]
    executor.paper_open = lambda paper_id: alive[0]
    executor.premium_source = lambda instrument: broker.price

    def polls(count):
        for _ in range(count):
            clock.advance(2)
            broker.move()
            executor.step()
            broker.check()

    executor.on_entry(paper(stop=135.0))
    executor.step()
    polls(rng.randint(0, 40))

    if rng.random() < 0.5:              # the broker recovers while the paper position is still open
        broker.fault = 0.0
        broker.price = 160.0
        polls(60)
        broker.price = 160.0
        clock.advance(31)
        executor.step()
        if broker.held:
            assert executor.open_trade() is not None, "a holding the engine does not know about"
            assert any(o["type"] == "SL" for o in broker.working()), "held without an exchange stop"
        broker.fault = 0.25

    alive[0] = False
    executor.on_exit(paper(stop=135.0, exit_premium=broker.price, bid=broker.price))
    executor.step()
    polls(rng.randint(0, 20))
    broker.fault = 0.0
    polls(120)
    assert executor.flat(), f"not flat: {executor.open_trade()} {executor.book.unknown_entry}"
    assert broker.held == 0 and broker.working() == [], broker.history

    trades = [t for t in executor.book.trades if t.state == ex.CLOSED]
    sold = sum(o["filled"] for o in broker.orders.values() if o["side"] == "SELL")
    if trades and "BROKER_FLAT" not in trades[0].note:
        assert trades[0].sold == sold, "booked sales differ from the broker's"
    assert len(broker.orders) < 80, "order flood"
    return broker


@pytest.mark.parametrize("block", range(8))
def test_no_broker_fault_leaves_the_engine_short_doubled_or_unprotected(tmp_path, block):
    for seed in range(block * 25, block * 25 + 25):
        folder = tmp_path / str(seed)
        folder.mkdir()
        try:
            run(folder, seed)
        except AssertionError as error:
            raise AssertionError(f"seed {seed}: {error}") from error


def test_the_simulated_broker_really_exercises_the_faults(tmp_path):
    """Guard against a simulator that quietly stops producing trouble."""
    kinds = set()
    for seed in range(60):
        folder = tmp_path / str(seed)
        folder.mkdir()
        for order in run(folder, seed).orders.values():
            kinds.add((order["side"], order["type"], order["status"], 0 < order["filled"] < order["qty"]))
    assert {("BUY", "LIMIT", "complete", False), ("BUY", "LIMIT", "cancelled", True),
            ("SELL", "SL", "rejected", False), ("SELL", "SL", "cancelled", False)} <= kinds
