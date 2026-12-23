"""Crash injection (9 Nov): the process dies at the worst moments of the order lifecycle;
a new executor built from disk against the same broker must leave nothing untracked,
sent twice, or unprotected. Fake broker / dry-run client only; no network, no orders."""
import pytest

from app.live import executor as ex
from app.live.orders import OrderUncertain
from tests.test_live_executor import FakeOrders, RecordingSession, close, dry, enter, make, paper


class Crash(BaseException):
    """The process dying: no handler in the executor catches it."""


def crash_on_save_after(executor, orders, order_type, side=None):
    """Kill the process at the first record write after a matching order reached the broker."""
    real_place, sent = orders.place, []

    def place(**order):
        order_id = real_place(**order)
        if order["order_type"] == order_type and (side is None or order["side"] == side):
            sent.append(order_id)
        return order_id
    orders.place = place
    real_save = executor._save

    def save():
        if sent:
            raise Crash()
        if not executor.book.unknown_entry:     # the note made before a BUY is sent is lost too
            real_save()
    executor._save = save
    return lambda: setattr(orders, "place", real_place)


def restart(tmp_path, orders):
    again, mail, clock = make(tmp_path, orders=orders)
    notes = again.start()
    return again, mail, clock, notes


def run_for(executor, clock, seconds):
    for _ in range(int(seconds / 2)):
        clock.advance(2)
        executor.step()


def sellers(orders):
    return [o for o in orders.orders.values() if o["side"] == "SELL"
            and o["status"] not in ("complete", "rejected", "cancelled")]


def test_crash_after_a_filled_buy_reached_the_broker_but_before_it_was_recorded(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    undo = crash_on_save_after(executor, orders, "LIMIT", "BUY")
    with pytest.raises(Crash):
        enter(executor)
    undo()
    assert orders.held == {"NSE_FO|1": 130}                       # real holding, no record of it
    again, mail, clock, notes = restart(tmp_path, orders)
    run_for(again, clock, 30)
    assert len(orders.placed("BUY")) == 1                        # never bought twice
    trade = again.book.trades[0]
    assert trade.note == ex.UNRECORDED_ENTRY and trade.state == ex.CLOSED and orders.held == {}
    assert "UNRECORDED_ENTRY" in again.book.halted               # no new entries after it
    assert any("unrecorded" in n for n in notes)


def test_crash_after_a_working_buy_reached_the_broker_cancels_it(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, _ = make(tmp_path, orders)
    undo = crash_on_save_after(executor, orders, "LIMIT", "BUY")
    with pytest.raises(Crash):
        enter(executor)
    undo()
    again, _, clock, _ = restart(tmp_path, orders)
    assert again.book.trades[0].state == ex.NOT_FILLED
    assert orders.held == {} and orders.placed("SELL") == [] and len(orders.placed("BUY")) == 1


def test_crash_after_the_stop_reached_the_broker_adopts_it_never_a_second(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    undo = crash_on_save_after(executor, orders, "SL")
    with pytest.raises(Crash):
        enter(executor)
    undo()
    again, _, clock, notes = restart(tmp_path, orders)
    trade = again.open_trade()
    assert trade.stop_order_id and len(orders.placed("SELL", "SL")) == 1 and len(sellers(orders)) == 1
    assert any("stop" in n and "found" in n for n in notes)
    close(again)
    assert again.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_crash_while_an_exit_sell_is_working_adopts_it_never_sells_twice(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    orders.sell_fills = False
    real_status = orders.status

    def status(order_id):
        if orders.orders[order_id]["side"] == "SELL" and orders.orders[order_id]["type"] == "LIMIT":
            raise Crash()                                         # dies right after the SELL went out
        return real_status(order_id)
    orders.status = status
    with pytest.raises(Crash):
        close(executor)
    orders.status = real_status
    exit_order = next(o for o in orders.orders.values() if o["side"] == "SELL" and o["type"] == "LIMIT")
    again, _, clock, notes = restart(tmp_path, orders)
    trade = again.open_trade()
    assert trade.exit_order_id == exit_order["order_id"] and trade.exit_pending
    orders.sell_fills = True
    for _ in range(20):
        clock.advance(2)
        again.step()
        assert len(sellers(orders)) <= 1                          # the adopted sell, or one after it ended
    trade = again.book.trades[0]
    assert trade.state == ex.CLOSED and trade.sold == 130 and orders.held == {}


def test_crash_with_an_open_position_resumes_it_when_the_paper_position_is_restored(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    calls = len(orders.calls)
    again, _, clock, notes = restart(tmp_path, orders)            # process died between polls
    again.paper_open = lambda pid: True
    run_for(again, clock, 60)
    assert again.open_trade().remaining == 130 and any("resumed" in n for n in notes)
    assert [c for c in orders.calls[calls:] if c[0] == "place"] == []   # nothing new sent
    close(again)
    assert again.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_crash_with_an_open_position_closes_it_when_the_paper_position_is_not_restored(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    again, _, clock, _ = restart(tmp_path, orders)
    again.paper_open = lambda pid: False
    run_for(again, clock, 30)
    assert again.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_crash_mid_exit_after_the_stop_was_cancelled_finishes_the_exit(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    real_place = orders.place

    def place(**order):
        if order["side"] == "SELL" and order["order_type"] == "LIMIT":
            raise Crash()                                         # dies with the stop already cancelled
        return real_place(**order)
    orders.place = place
    with pytest.raises(Crash):
        close(executor)
    orders.place = real_place
    assert sellers(orders) == []                                  # unprotected at the moment of death
    again, _, clock, _ = restart(tmp_path, orders)
    run_for(again, clock, 30)
    assert again.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_a_stray_working_engine_order_for_a_closed_trade_is_cancelled(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    close(executor)
    orders.sell_fills = False
    orders._add("NSE_FO|1", "SELL", 130, "LIMIT", 150.0, 0.0, "exit9-P1")   # left behind by a crash
    stray = list(orders.orders)[-1]
    again, _, _, notes = restart(tmp_path, orders)
    assert orders.orders[stray]["status"] == "cancelled" and any("stray" in n for n in notes)


def test_the_owners_own_orders_are_never_touched(tmp_path):
    orders = FakeOrders()
    orders._add("NSE_FO|7", "BUY", 65, "LIMIT", 90.0, 0.0, "")              # untagged: the owner's
    orders._add("NSE_FO|8", "SELL", 65, "LIMIT", 95.0, 0.0, "my-own-tag")
    again, _, _, _ = restart(tmp_path, orders)
    assert [c for c in orders.calls if c[0] == "cancel"] == [] and again.book.trades == []


def test_order_book_unreadable_at_restart_halts_new_entries(tmp_path):
    orders = FakeOrders()

    def down():
        raise OrderUncertain("timed out")
    orders.order_book = down
    again, _, _, notes = restart(tmp_path, orders)
    assert "ORDER_BOOK_UNREADABLE" in again.book.halted


def test_dry_run_crash_after_a_buy_is_recovered_from_its_saved_order_record(tmp_path):
    session = RecordingSession()
    executor, _, _, quotes = dry(tmp_path, session=session, premium=150.0)
    real_save, placed = executor._save, []
    real_place = executor.orders.place

    def place(**order):
        order_id = real_place(**order)
        placed.append(order_id)
        return order_id

    def save():
        if placed:
            raise Crash()
        if not executor.book.unknown_entry:     # as above
            real_save()
    executor.orders.place, executor._save = place, save
    with pytest.raises(Crash):
        executor.on_entry(paper(ask=150.0, bid=150.0))
        executor.step()
    again, _, _, _ = dry(tmp_path, session=session, premium=150.0)   # dry orders reloaded from disk
    again.start()
    for _ in range(15):
        again.clock.advance(2)
        again.step()
    trade = again.book.trades[0]
    assert trade.note == ex.UNRECORDED_ENTRY and trade.state == ex.CLOSED
    assert not any(again.orders.held.values())
    assert [c for c in session.calls if "/order/" in c[1]] == []      # nothing ever sent


def test_restart_never_readopts_an_exit_that_was_already_accounted(tmp_path):
    """Codex round 1: a completed partial exit stays in today's order book after its id is
    cleared from the trade; a restart must not book its fills again."""
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders, max_lots=2)
    enter(executor)
    close(executor, exit_premium=170.0, fraction=0.5)              # partial exit completed
    trade = executor.open_trade()
    assert trade.remaining == 65 and trade.sold == 65 and not trade.exit_order_id
    again, _, clock, notes = restart(tmp_path, orders)
    trade = again.open_trade()
    assert trade.remaining == 65 and trade.sold == 65 and not trade.exit_pending
    assert not any("found after restart" in n for n in notes)
    close(again, exit_premium=160.0)
    final = again.book.trades[0]
    assert final.state == ex.CLOSED and final.sold == 130 and orders.held == {}


def test_a_record_from_before_the_order_list_is_never_double_booked(tmp_path):
    """Codex round 3: a pre-9-Nov record (no orders_seen) restarted after a partial exit."""
    import json
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders, max_lots=2)
    enter(executor)
    close(executor, exit_premium=170.0, fraction=0.5)
    state_path = tmp_path / "2026-11-09" / "live_state.json"
    record = json.loads(state_path.read_text(encoding="utf-8"))
    for trade in record["trades"]:
        trade.pop("orders_seen", None)                             # written by the older code
    state_path.write_text(json.dumps(record), encoding="utf-8")
    again, _, _, notes = restart(tmp_path, orders)
    trade = again.open_trade()
    assert trade.remaining == 65 and trade.sold == 65 and not trade.exit_pending
    assert not any("found after restart" in n for n in notes)
