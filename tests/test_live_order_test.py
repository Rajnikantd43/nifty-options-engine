"""Operator one-lot execution test: every broker response path, simulated. No network.

ScriptedBroker answers place/status/modify/cancel/order_book/positions from a script, so each
response the brief names (accepted, rejected, partially filled, filled, cancelled, unknown, timed
out) is exercised, and the invariant is checked every time: when the test ends, no test BUY can
still fill unseen and the broker position is flat, or the operator is told exactly what to do.
"""
import ast
from datetime import datetime
from pathlib import Path

import pytest

from app.live.executor import DryRunOrders
from app.live.orders import OrderError, OrderStatus, OrderUncertain
from scripts import live_order_test as t

KEY = "NSE_FO|45401"
OPEN = datetime(2026, 11, 13, 10, 30)        # a Friday, inside the window
TERMINAL = ("complete", "rejected", "cancelled")


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ScriptedBroker:
    """A minimal exchange. Orders: id -> dict(side, qty, filled, status, price, tag, type).
    Hooks let a test change what happens on place/modify/cancel/status."""

    def __init__(self, held=0):
        self.orders, self.calls, self.held = {}, [], {KEY: held} if held else {}
        self.on_place = None          # fn(order) -> None or raises
        self.on_modify = None
        self.on_cancel = None
        self.on_status = None
        self.fail_status = 0          # next N status reads raise OrderUncertain
        self.book_fails = False

    def _fill(self, order, qty):
        order["filled"] += qty
        sign = 1 if order["side"] == "BUY" else -1
        self.held[KEY] = self.held.get(KEY, 0) + sign * qty
        if order["filled"] >= order["qty"]:
            order["status"] = "complete"

    def place(self, *, instrument_token, side, quantity, order_type, price, trigger_price, tag):
        self.calls.append(("place", side, order_type, quantity, price, tag))
        order = dict(id=f"O{len(self.orders) + 1}", side=side, qty=quantity, filled=0, status="open",
                     price=price, tag=tag, type=order_type, instrument=instrument_token)
        if order_type == "SL":
            order["status"] = "trigger pending"
        self.orders[order["id"]] = order
        if self.on_place:
            self.on_place(order)
        elif side == "SELL" and order_type == "LIMIT":
            self._fill(order, quantity)            # exits fill by default
        return order["id"]

    def status(self, order_id):
        self.calls.append(("status", order_id))
        if self.fail_status:
            self.fail_status -= 1
            raise OrderUncertain("status timed out")
        o = self.orders[order_id]
        if self.on_status:
            self.on_status(o)
        return OrderStatus(order_id, o["status"], o["filled"], o["qty"] - o["filled"], o["price"] if o["filled"] else 0.0,
                           o.get("message", ""))

    def modify(self, order_id, *, order_type, price, trigger_price, quantity=None):
        self.calls.append(("modify", order_id, price))
        if self.on_modify:
            self.on_modify(self.orders[order_id])
        o = self.orders[order_id]
        if o["status"] in TERMINAL:
            raise OrderError("UDAPI100041 order already completed/cancelled")
        o["price"] = price

    def cancel(self, order_id):
        self.calls.append(("cancel", order_id))
        o = self.orders[order_id]
        if self.on_cancel:
            self.on_cancel(o)
            return
        if o["status"] in TERMINAL:
            raise OrderError("UDAPI100041 order already completed/cancelled")
        o["status"] = "cancelled"

    def order_book(self):
        if self.book_fails:
            raise OrderUncertain("book timed out")
        return [{"order_id": o["id"], "tag": o["tag"], "status": o["status"], "instrument_token": o["instrument"],
                 "transaction_type": o["side"]} for o in self.orders.values()]

    def positions(self):
        return {k: v for k, v in self.held.items() if v}


def run(broker, round_trip=False, bid=196.2, ask=196.55, max_price=220.0):
    clock = Clock()
    quote = lambda: t.Quote(bid, ask, None)  # noqa: E731
    report = t.run_sequence(broker, quote, t.Report("simulate", KEY), instrument=KEY, lot=65,
                            max_price=max_price, round_trip=round_trip, sleep=clock.sleep, clock=clock)
    return report


def names(report):
    return [s["step"] for s in report.steps]


def no_live_test_buy(broker):
    return all(o["status"] in TERMINAL for o in broker.orders.values() if o["side"] == "BUY")


# ------------------------------------------------------------------ accepted / normal

def test_lifecycle_verifies_state_before_modify_and_cancel_and_ends_flat():
    b = ScriptedBroker()
    r = run(b)
    assert r.outcome == "LIFECYCLE_OK"
    seq = names(r)
    assert seq.index("A_STATE_BEFORE_MODIFY") < seq.index("A_MODIFY") < seq.index("A_STATE_AFTER_MODIFY")
    assert seq.index("A_CLOSE_STATE_BEFORE_CANCEL") < seq.index("A_CLOSE_CANCEL_REQUESTED")
    assert "A_CLOSE_STATE_AFTER_CANCEL" in seq and "RECONCILE_BROKER_STATE" in seq
    order = b.orders["O1"]
    assert order["status"] == "cancelled" and order["filled"] == 0 and order["price"] < 196.2 * 0.86
    assert order["tag"].startswith("optest-") and not t.ENGINE_TAG.match(order["tag"])
    assert b.positions() == {}


def test_round_trip_buys_protects_exits_and_ends_flat():
    b = ScriptedBroker()
    b.on_place = lambda o: b._fill(o, o["qty"]) if (o["side"] == "BUY" and o["price"] > 190) or (
        o["side"] == "SELL" and o["type"] == "LIMIT") else None
    r = run(b, round_trip=True)
    assert r.outcome == "ROUND_TRIP_OK" and b.positions() == {} and no_live_test_buy(b)
    assert "B_PLACE_EXCHANGE_STOP" in names(r) and "B_STOP_CLOSE_STATE_AFTER_CANCEL" in names(r)


# ------------------------------------------------------------------ conflicts (requirement 4)

def test_existing_position_in_the_instrument_sends_nothing():
    b = ScriptedBroker(held=65)
    r = run(b)
    assert r.outcome == "CONFLICT" and not [c for c in b.calls if c[0] == "place"]


def test_existing_working_order_in_the_instrument_sends_nothing():
    b = ScriptedBroker()
    b.orders["M1"] = dict(id="M1", side="BUY", qty=65, filled=0, status="open", price=150, tag="", type="LIMIT",
                          instrument=KEY)
    r = run(b)
    assert r.outcome == "CONFLICT" and not [c for c in b.calls if c[0] == "place"]


def test_unreadable_broker_state_sends_nothing():
    b = ScriptedBroker()
    b.book_fails = True
    r = run(b)
    assert r.outcome == "PREFLIGHT_UNREADABLE" and not [c for c in b.calls if c[0] == "place"]


# ------------------------------------------------------------------ unexpected fills in phase A

def test_full_fill_on_placement_is_sold_back_and_flat():
    b = ScriptedBroker()
    b.on_place = lambda o: b._fill(o, o["qty"])
    r = run(b)
    assert r.outcome == "UNEXPECTED_FILL_SOLD_BACK_FLAT" and b.positions() == {} and "A_CLOSE_FILLED" in names(r)
    assert not [c for c in b.calls if c[0] == "modify"]            # never modifies a filled order


def test_partial_fill_closes_the_remainder_before_selling_the_filled_part():
    """G1: the unfilled remainder is cancelled for certain BEFORE the filled part is sold."""
    b = ScriptedBroker()
    b.on_place = lambda o: b._fill(o, 25) if o["side"] == "BUY" else b._fill(o, o["qty"])
    r = run(b)
    seq = [c for c in b.calls if c[0] in ("cancel", "place")]
    cancel_at = seq.index(("cancel", "O1"))
    sell_at = next(i for i, c in enumerate(seq) if c[0] == "place" and c[1] == "SELL")
    assert cancel_at < sell_at
    assert r.outcome == "UNEXPECTED_FILL_SOLD_BACK_FLAT" and b.positions() == {} and no_live_test_buy(b)
    assert [c for c in b.calls if c[0] == "place" and c[1] == "SELL"][0][3] == 25     # only what filled


def test_fill_racing_the_modify_is_detected_and_sold_back():
    """G2: modify refused because the order just filled -> the fill is found and closed out."""
    b = ScriptedBroker()
    b.on_modify = lambda o: b._fill(o, o["qty"])
    r = run(b)
    assert "A_MODIFY" in names(r) and r.outcome == "UNEXPECTED_FILL_SOLD_BACK_FLAT" and b.positions() == {}


def test_fill_during_cancel_is_detected_and_sold_back():
    b = ScriptedBroker()

    def cancel(o):
        if o["side"] == "BUY":
            b._fill(o, o["qty"])               # filled instead of cancelled
        else:
            o["status"] = "cancelled"
    b.on_cancel = cancel
    r = run(b)
    assert r.outcome == "UNEXPECTED_FILL_SOLD_BACK_FLAT" and b.positions() == {} and "A_CLOSE_FILLED" in names(r)


# ------------------------------------------------------------------ rejected / unknown / timed out

def test_place_rejected_by_broker_stops_with_nothing_open():
    b = ScriptedBroker()

    def reject(o):
        del b.orders[o["id"]]
        raise OrderError("UDAPI1154 static IP restriction")
    b.on_place = reject
    r = run(b)
    assert r.outcome == "A_PLACE_REJECTED" and b.orders == {}


def test_exchange_rejection_after_acceptance_is_closed_and_reported():
    b = ScriptedBroker()

    def rejected(o):
        o.update(status="rejected", message="price outside the allowed range")
    b.on_place = rejected
    r = run(b)
    assert r.outcome == "A_ENDED_BEFORE_MODIFY" and not [c for c in b.calls if c[0] == "modify"]
    assert r.steps[-1]["message"] == "price outside the allowed range"


def test_unknown_place_found_by_tag_is_closed():
    """G3: a timed-out place that DID reach the broker is found by its tag and cancelled."""
    b = ScriptedBroker()
    real_place = b.place

    def place(**order):
        real_place(**order)
        raise OrderUncertain("place timed out")
    b.place = place
    r = run(b)
    assert "A_PLACE_BUY_BELOW_MARKET_FOUND_BY_TAG" in names(r)
    assert no_live_test_buy(b) and b.positions() == {}


def test_unknown_place_not_found_stops_and_names_the_tag():
    b = ScriptedBroker()

    def place(**order):
        raise OrderUncertain("place timed out")
    b.place = place
    r = run(b)
    assert r.outcome == "ORDER_OUTCOME_UNKNOWN" and r.steps[-1]["tag"].startswith("optest-A")


def test_status_timeouts_are_retried_then_the_order_is_still_closed():
    """G4: transient status failures never leave a working order behind."""
    b = ScriptedBroker()
    b.fail_status = 2
    r = run(b)
    assert r.outcome == "LIFECYCLE_OK" and no_live_test_buy(b)


def test_cancel_that_never_confirms_stops_and_tells_the_operator():
    b = ScriptedBroker()
    b.on_cancel = lambda o: None             # request accepted, order stays open forever
    r = run(b)
    assert r.outcome == "A_CLOSE_CLOSE_UNCONFIRMED" and "Upstox app" in r.steps[-1]["action"]
    assert not [c for c in b.calls if c[0] == "place" and c[1] == "SELL"]


def test_modify_rejected_still_closes_the_order_and_reports_it():
    b = ScriptedBroker()

    def refuse(o):
        raise OrderError("UDAPI1030 'price' is not required")
    b.on_modify = refuse
    r = run(b)
    assert r.outcome == "A_MODIFY_FAILED_ORDER_CLOSED" and no_live_test_buy(b)


def test_modify_timed_out_still_closes_the_order():
    b = ScriptedBroker()

    def slow(o):
        raise OrderUncertain("modify timed out")
    b.on_modify = slow
    r = run(b)
    assert r.outcome == "A_MODIFY_FAILED_ORDER_CLOSED" and no_live_test_buy(b)


# ------------------------------------------------------------------ phase B protective stop / exits

def test_unconfirmed_stop_cancel_never_sells_again():
    b = ScriptedBroker()
    b.on_place = lambda o: b._fill(o, o["qty"]) if o["side"] == "BUY" and o["price"] > 190 else None

    def cancel(o):
        if o["type"] != "SL":
            o["status"] = "cancelled"
    b.on_cancel = cancel
    r = run(b, round_trip=True)
    assert r.outcome == "STOP_CANCEL_UNCONFIRMED"
    assert not [c for c in b.calls if c[0] == "place" and c[1] == "SELL" and c[2] == "LIMIT"]


def test_exit_that_does_not_fill_is_closed_and_retried_lower_then_flat():
    b = ScriptedBroker()
    attempts = []

    def place(o):
        if o["side"] == "BUY" and o["price"] > 190:
            b._fill(o, o["qty"])
        elif o["side"] == "SELL" and o["type"] == "LIMIT":
            attempts.append(o["price"])
            if len(attempts) == 2:
                b._fill(o, o["qty"])           # only the second, lower exit fills
    b.on_place = place
    r = run(b, round_trip=True)
    assert r.outcome == "ROUND_TRIP_OK" and len(attempts) == 2 and attempts[1] < attempts[0]
    assert b.positions() == {}


def test_exit_never_sells_more_than_the_broker_holds():
    b = ScriptedBroker()
    b.on_place = lambda o: b._fill(o, o["qty"]) if o["side"] == "BUY" else (
        b._fill(o, o["qty"]) if o["type"] == "LIMIT" else None)
    real_positions = b.positions
    b.positions = lambda: {KEY: min(real_positions().get(KEY, 0), 40)} if real_positions().get(KEY) else {}
    run(b)
    sells = [c for c in b.calls if c[0] == "place" and c[1] == "SELL"]
    assert sells and all(c[3] <= 40 for c in sells)


def test_two_failed_exits_hand_over_with_the_quantity():
    b = ScriptedBroker()
    b.on_place = lambda o: b._fill(o, o["qty"]) if o["side"] == "BUY" else None   # exits never fill
    r = run(b)
    assert r.outcome == "NOT_FLAT_AFTER_TWO_EXITS" and r.steps[-1]["qty"] == 65
    assert all(o["status"] in TERMINAL for o in b.orders.values())                 # nothing left working


# ------------------------------------------------------------------ guards, phrase, separation

@pytest.mark.parametrize("change, fragment", [
    (dict(instrument="NSE_INDEX|Nifty 50"), "NSE_FO"),
    (dict(quantity=130), "exactly one lot"),
    (dict(max_price=900.0), "--max-price"),
    (dict(now=datetime(2026, 11, 13, 9, 10)), "test window"),
    (dict(now=datetime(2026, 11, 14, 10, 30)), "test window"),          # Saturday
    (dict(engine_running=True, live_stop=False), "LIVE_STOP is absent"),
    (dict(engine_open_trade=True), "open or pending real trade"),
    (dict(ips_ok=False), "static IP"),
    (dict(funds_ok=False), "funds"),
])
def test_execute_guards_refuse(change, fragment):
    base = dict(instrument=KEY, max_price=220.0, lot=65, quantity=65, now=OPEN, engine_running=False,
                live_stop=False, engine_open_trade=False, funds_ok=True, ips_ok=True)
    base.update(change)
    assert any(fragment in e for e in t.guard_errors(**base))


def test_engine_running_is_allowed_only_behind_live_stop_and_flat():
    ok = dict(instrument=KEY, max_price=220.0, lot=65, quantity=65, now=OPEN, engine_running=True,
              live_stop=True, engine_open_trade=False, funds_ok=True, ips_ok=True)
    assert t.guard_errors(**ok) == []


def test_confirmation_phrase_names_mode_instrument_and_price():
    assert t.confirmation_phrase(KEY, 220, True) == "ROUND TRIP 1 LOT NSE_FO|45401 MAX 220.00"
    assert t.confirmation_phrase(KEY, 220, False).startswith("LIFECYCLE 1 LOT")


def test_the_tool_never_imports_the_engine_or_touches_paper_mode():
    source = Path(t.__file__).read_text(encoding="utf-8")
    imported = {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("app.engine", "app.analysis", "app.risk")) for m in imported)
    assert "paper_mode" not in source.replace("PAPER_MODE", "")


def test_simulate_mode_end_to_end_with_dry_run_orders(capsys):
    code = t.main(["simulate", "--instrument", KEY, "--max-price", "220", "--round-trip",
                   "--bid", "196.2", "--ask", "196.55"])
    assert code == 0 and '"outcome": "ROUND_TRIP_OK"' in capsys.readouterr().out
