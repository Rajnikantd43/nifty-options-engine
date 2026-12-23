"""Defects found when the 23 Dec 2026 order-safety draft was itself reviewed, one test each. No network.

Every test here fails on that draft, except the one that guards the new holding check itself
(test_a_positions_feed_that_goes_empty_never_closes_a_held_position). The randomised counterpart is test_live_executor_harsh.py."""

from types import SimpleNamespace

import pytest

from app.engine import runner as runner_module
from app.live import executor as ex
from app.live.orders import OrderError, OrderStatus, OrderUncertain
from tests.test_live_executor import FakeOrders, close, enter, make, working
from tests.test_order_safety_dec23 import Reply, client, poll

KEY = "NSE_FO|1"


def sold_in_the_app(orders, quantity=130):
    """The owner sells by hand: positions drop and the order book shows an untagged SELL."""
    order_id = orders._add(KEY, "SELL", quantity, "LIMIT", 170.0, 0.0, "")
    orders.orders[order_id].update(status="complete", filled=quantity)


# ------------------------------------------------ an empty or late answer is not a flat account

@pytest.mark.parametrize("read", ["positions", "order_book"])
@pytest.mark.parametrize("data", [None, {}, "?"], ids=["null", "object", "text"])
def test_a_reply_without_a_list_is_an_error_not_an_empty_account(read, data):
    with pytest.raises(OrderError):
        getattr(client(Reply(200, {"status": "success", "data": data})), read)()


@pytest.mark.parametrize("field", ["filled_quantity", "average_price"])
def test_an_unreadable_status_is_an_order_error(field):
    """It was a ValueError: it escaped the sell loop and the exit order on the exchange was forgotten."""
    body = {"status": "success", "data": {"status": "open", field: "n/a"}}
    with pytest.raises(OrderError):
        client(Reply(200, body)).status("O1")


def test_an_exit_whose_status_cannot_be_read_is_never_sent_twice(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    orders.sell_fills = False
    broken = client(Reply(200, {"status": "success", "data": {"status": "open", "filled_quantity": "n/a"}}))
    status = orders.status
    orders.status = lambda i: broken.status(i) if orders.orders[i]["type"] == "LIMIT" else status(i)
    close(executor)
    poll(executor, clock, 60)
    selling = [o for o in working(orders) if o["side"] == "SELL"]
    assert sum(o["qty"] for o in selling) <= 130


def test_a_position_the_feed_shows_late_is_not_written_off(tmp_path):
    """Positions showed nothing for 20 s after the fill: the draft closed the record after three reads
    (6 s) and cancelled the stop, leaving 130 units held with no stop and no record."""
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    held = orders.positions
    orders.positions = lambda: {}
    enter(executor)
    close(executor)
    poll(executor, clock, 20)
    assert executor.open_trade() is not None and [o["type"] for o in working(orders)] == ["SL"]
    orders.positions = held
    poll(executor, clock, 40)
    assert orders.held == {} and executor.book.trades[0].sold == 130


# ------------------------------------------------ the owner acts in the Upstox app

@pytest.mark.parametrize("quantity", [130, 65])
def test_a_position_cut_in_the_app_does_not_keep_a_stop_for_the_old_size(tmp_path, quantity):
    orders = FakeOrders()
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    executor.paper_open = lambda paper_id: True
    sold_in_the_app(orders, quantity)
    poll(executor, clock, 90)
    assert working(orders) == [] and orders.held == {} and executor.flat()
    assert "CHANGED_OUTSIDE" in executor.book.halted


def test_a_positions_feed_that_goes_empty_never_closes_a_held_position(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    executor.paper_open = lambda paper_id: True
    orders.positions = lambda: {}
    poll(executor, clock, 300)
    assert executor.open_trade().remaining == 130 and len(working(orders)) == 1
    assert orders.placed("SELL", "LIMIT") == []


def test_a_stop_is_not_placed_again_on_a_position_the_owner_closed(tmp_path):
    """The draft's own email invited the owner to act in the app, then its retry placed a SELL SL with
    nothing behind it."""
    orders = FakeOrders()
    real, refuse = orders.place, [True]

    def place(**order):
        if order["order_type"] == "SL" and refuse[0]:
            raise OrderError("HTTP 400")
        return real(**order)
    orders.place = place
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    body = next(body for subject, body in mail if "NO EXCHANGE STOP" in subject)
    assert "Consider placing one" not in body and "Do not place a stop yourself" in body
    sold_in_the_app(orders)
    refuse[0] = False
    poll(executor, clock, 60)
    assert working(orders) == [] and executor.flat()


def test_an_exit_is_sized_by_the_order_book_when_positions_are_behind(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    orders.positions = lambda: {KEY: 130}           # the sale below has not reached positions yet
    sold_in_the_app(orders)
    close(executor)
    poll(executor, clock, 60)
    assert orders.held == {} and orders.placed("SELL", "LIMIT") == []


# ------------------------------------------------ orders with an unknown outcome

def test_a_lost_sell_is_not_sent_again_within_seconds_at_shutdown(tmp_path):
    """close_all looks every half second: three looks passed in 1.5 s, before the order was visible."""
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    real, book, sent = orders.place, orders.order_book, []
    most = []

    def place(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL" and not sent:
            sent.append(clock())
            orders.fail_place, orders.record_anyway, orders.sell_fills = OrderUncertain("lost"), True, False
        order_id = real(**order)
        most.append(sum(o["qty"] for o in working(orders) if o["side"] == "SELL"))
        return order_id

    def order_book():
        late = sent and (clock() - sent[0]).total_seconds() < 6
        return [row for row in book() if not (late and str(row["tag"]).startswith("exit"))]
    orders.place, orders.order_book = place, order_book
    executor.sleep = clock.advance
    executor.close_all("ENGINE_SHUTDOWN", 0.2)
    assert max(most, default=0) <= 130, "two sells working at once"
    orders.sell_fills = True
    poll(executor, clock, 60)
    assert orders.held == {} and executor.flat()


class Died(BaseException):
    pass


@pytest.mark.parametrize("kind", ["BUY", "SL", "LIMIT"])
def test_an_order_sent_just_before_a_crash_is_known_after_it(tmp_path, kind):
    """The process dies between the exchange accepting an order and its id being saved, and the order
    book does not show the order yet when START reads it (it reads it only once)."""
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders)
    real, book, hidden = orders.place, orders.order_book, []

    def place(**order):
        order_id = real(**order)
        if not hidden and kind in (order["side"], order["order_type"]) and (kind != "LIMIT" or order["side"] == "SELL"):
            hidden.append(order_id)
            raise Died
        return order_id
    orders.place = place
    orders.order_book = lambda: [row for row in book() if row["order_id"] not in hidden]
    if kind == "LIMIT":
        orders.sell_fills = False
        enter(executor)
    with pytest.raises(Died):
        close(executor) if kind == "LIMIT" else enter(executor)

    again, _, clock = make(tmp_path, orders=orders)
    again.start(attempts=1)
    again.paper_open = lambda paper_id: kind != "LIMIT"
    poll(again, clock, 4)
    orders.order_book = book                        # now it shows
    for _ in range(30):
        clock.advance(2)
        again.step()
        assert sum(o["qty"] for o in working(orders) if o["side"] == "SELL") <= orders.held.get(KEY, 0)
    if kind == "LIMIT":
        orders.sell_fills = True
        poll(again, clock, 60)
        assert orders.held == {} and again.flat()
    else:
        trade = again.open_trade()
        assert trade.remaining == 130 and trade.stop_trigger == 135.0 and trade.note != ex.UNRECORDED_ENTRY
        assert [o["type"] for o in working(orders)] == ["SL"]


def test_a_partial_sale_is_saved_before_the_next_stop_is_sent(tmp_path):
    """Seed 347: the sale of one lot was only in memory when the stop for the other was sent. After a
    crash there the record said 130 and a stop for 130 joined the one for 65."""
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders)
    enter(executor)
    real = orders.place

    def place(**order):
        order_id = real(**order)
        if order["order_type"] == "SL":
            raise Died
        return order_id
    orders.place = place
    with pytest.raises(Died):
        close(executor, fraction=0.5)
    again, _, _ = make(tmp_path, orders=orders)
    assert again.open_trade().remaining == 65


def test_a_lost_buy_is_not_dropped_while_its_contract_is_held(tmp_path):
    orders = FakeOrders()
    orders.fail_place, orders.record_anyway = OrderUncertain("timed out"), True
    book, orders.order_book = orders.order_book, lambda: []
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    poll(executor, clock, 200)                      # filled and in positions, still not in the order book
    assert executor.book.unknown_entry
    orders.order_book = book
    poll(executor, clock, 4)
    assert executor.open_trade().stop_order_id


# ------------------------------------------------ the exchange stop

def test_a_stop_rejected_only_after_validation_still_backs_off(tmp_path):
    """The draft called a stop accepted as soon as it was seen working, which reset its back-off."""
    orders = FakeOrders()
    add, status, seen = orders._add, orders.status, {}

    def pending(*args):
        order_id = add(*args)
        if args[3] == "SL":
            orders.orders[order_id]["status"] = "validation pending"
        return order_id

    def look(order_id):
        seen[order_id] = seen.get(order_id, 0) + 1
        if orders.orders[order_id]["type"] == "SL" and seen[order_id] > 1:
            orders.orders[order_id]["status"] = "rejected"
        return status(order_id)
    orders._add, orders.status = pending, look
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    poll(executor, clock, 300)
    assert len(orders.placed("SELL", "SL")) <= 15
    assert "NO_EXCHANGE_STOP" in executor.book.halted
    assert sum("NO EXCHANGE STOP" in subject for subject, _ in mail) == 1


def test_an_outage_sends_one_unknown_outcome_email_not_one_per_retry(tmp_path):
    orders = FakeOrders()
    real = orders.place

    def place(**order):
        if order["order_type"] == "SL":
            raise OrderUncertain("timed out")
        return real(**order)
    orders.place = place
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    poll(executor, clock, 580)
    assert sum("OUTCOME UNKNOWN" in subject for subject, _ in mail) == 1


def test_a_cancel_that_takes_a_second_is_not_a_failed_exit(tmp_path):
    orders = FakeOrders()
    executor, mail, clock = make(tmp_path, orders=orders)
    executor.sleep = clock.advance
    enter(executor)
    asked, status = {}, orders.status

    def look(order_id):
        if order_id in asked and (clock() - asked[order_id]).total_seconds() >= 0.9:
            orders.orders[order_id]["status"] = "cancelled"
        return status(order_id)
    orders.cancel, orders.status = lambda i: asked.setdefault(i, clock()), look
    close(executor)
    assert orders.held == {} and not executor.book.halted
    assert not any("EXIT NOT FILLED" in subject for subject, _ in mail)


# ------------------------------------------------ half-updated replies and stale prices

@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_complete_with_nothing_filled_is_read_again(tmp_path, side):
    assert not OrderStatus("O1", "complete", 0, 0, 0.0).terminal
    orders = FakeOrders()
    status, early = orders.status, [6]

    def look(order_id):
        o = orders.orders[order_id]
        if o["side"] == side and o["type"] == "LIMIT" and early[0]:
            early[0] -= 1
            return OrderStatus(order_id, "complete", 0, 0, 0.0)
        return status(order_id)
    orders.status = look
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    poll(executor, clock, 20)
    assert executor.open_trade().remaining == 130 and executor.open_trade().stop_order_id
    early[0] = 40
    close(executor)
    poll(executor, clock, 60)
    assert orders.held == {} and executor.flat()


@pytest.mark.parametrize("which", ["stop", "exit"])
def test_a_sale_without_a_price_is_not_booked_at_zero(tmp_path, which):
    """The draft fixed this for the BUY only: a sale at Rs 0 reads as the whole premium lost."""
    orders = FakeOrders()
    status = orders.status
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    executor.premium_source = lambda instrument: 149.0
    executor.step()

    def look(order_id):
        s = status(order_id)
        return OrderStatus(order_id, s.status, s.filled_quantity, s.pending_quantity, 0.0)
    orders.status = look
    if which == "exit":
        close(executor, exit_premium=149.0)
    else:
        stop = next(o for o in working(orders))
        stop.update(status="complete", filled=130)
        orders.held.clear()
        executor.step()
    assert executor.book.trades[0].sold == 130 and executor.day_pnl() > -1_000


def test_an_exit_without_a_fresh_quote_still_reaches_a_price_that_halved(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    real, bid = orders.place, 70.0                  # last seen 149, no quote since

    def place(**order):
        if order["side"] == "SELL" and order["order_type"] == "LIMIT":
            orders.sell_fills = order["price"] <= bid
        return real(**order)
    orders.place = place
    close(executor, exit_premium=149.0)
    poll(executor, clock, 600)
    assert orders.held == {} and executor.flat()


def test_the_contract_of_an_open_real_position_stays_subscribed():
    """The paper position is closed but its real exit is still being retried."""
    sent = {}
    feed = SimpleNamespace(subscriptions=lambda: {KEY: "full"}, unsubscribe=lambda keys: sent.update(off=set(keys)),
                           subscribe=lambda keys, mode: sent.update(on=set(keys)))
    runner = SimpleNamespace(
        state=SimpleNamespace(spot=25_000.0), feed=feed, engine=SimpleNamespace(position=None),
        registry=SimpleNamespace(keys_for_window=lambda spot: ["NSE_FO|2"]),
        settings=SimpleNamespace(instruments=SimpleNamespace(underlying_key="U", vix_key="V")),
        live=SimpleNamespace(open_trade=lambda: SimpleNamespace(instrument=KEY)))
    runner_module.Runner._subscribe_options(runner)
    assert KEY in sent["on"] and KEY not in sent["off"]


def test_a_buy_that_cannot_be_recorded_is_not_sent(tmp_path, monkeypatch):
    """The first failed write used to be noticed only after the BUY was at the exchange."""
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders)

    def full(*args):
        raise OSError("disk full")
    monkeypatch.setattr(ex.os, "replace", full)
    enter(executor)
    assert orders.placed("BUY") == [] and executor.persist_failed and executor.flat()


def test_a_partial_exit_after_the_owner_sold_a_lot_leaves_no_stop_behind(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    executor.paper_open = lambda paper_id: True
    sold_in_the_app(orders, 65)
    close(executor, fraction=0.5)
    assert sum(o["qty"] for o in working(orders)) <= orders.held.get(KEY, 0)
    poll(executor, clock, 60)
    assert working(orders) == [] and orders.held == {} and executor.flat()


def test_a_stop_fill_seen_first_in_positions_is_not_blamed_on_the_owner(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    executor.paper_open = lambda paper_id: True
    stop = working(orders)[0]
    stop.update(status="complete", filled=130, price=135.0)
    orders.held.clear()
    status, down = orders.status, [True]

    def look(order_id):
        if down[0]:
            raise OrderUncertain("timed out")
        return status(order_id)
    orders.status = look
    poll(executor, clock, 40)
    down[0] = False
    poll(executor, clock, 4)
    assert executor.flat() and executor.book.trades[0].sold == 130 and not executor.book.halted


def test_a_buy_with_an_unknown_outcome_is_exposure_for_everything_that_reads_the_record(tmp_path, monkeypatch):
    """The watchdog, the order test script and the daily report looked only at the trades."""
    import json
    from datetime import datetime

    from app.reports import daily_report
    from scripts import engine_watchdog, live_order_test
    record = {"day": "2026-11-09", "trades": [], "unknown_entry": {"symbol": "NIFTY 25000 CE", "entry_limit": 150.0}}
    folder = tmp_path / datetime.now().strftime("%Y-%m-%d")
    folder.mkdir()
    (folder / "live_state.json").write_text(json.dumps(record), encoding="utf-8")
    assert engine_watchdog._live_open(folder)
    settings = SimpleNamespace(storage=SimpleNamespace(data_path=lambda: tmp_path))
    assert live_order_test.engine_state(settings)[2] is True
    real = daily_report.real_account(folder)
    assert real.entries_sent == real.pending == 1 and "OUTCOME UNKNOWN" in real.trades[0]
