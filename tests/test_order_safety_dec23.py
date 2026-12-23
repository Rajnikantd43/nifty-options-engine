"""Order-safety defects found in the 23 Dec 2026 review, one regression test each. No network."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
import requests

from app.config.settings import Settings
from app.engine import runner as runner_module
from app.live import executor as ex
from app.live.orders import OrderError, OrderUncertain, UpstoxOrderClient
from app.market_data.models import ExitAction, ExitReason
from app.positions import exit_engine
from tests.test_live_executor import FakeOrders, close, enter, make


class Reply:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        if self.body is None:
            raise ValueError("not JSON")
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def client(answer):
    def request(*args, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer
    return UpstoxOrderClient(Settings(upstox_access_token="synthetic"),
                             session=SimpleNamespace(request=request, proxies={}))


def place(orders):
    return orders.place(instrument_token="NSE_FO|1", side="BUY", quantity=65, order_type="LIMIT",
                        price=150.0, tag="nifty-P1")


# ------------------------------------------------ a lost answer is not a refusal

@pytest.mark.parametrize("answer", [
    requests.exceptions.ChunkedEncodingError("cut off"),
    requests.exceptions.ContentDecodingError("garbled"),
    Reply(200, None), Reply(200, {}), Reply(200, ["?"]), Reply(408, None), Reply(502, None),
], ids=["cut-off", "garbled", "not-json", "no-status", "list", "408", "502"])
def test_an_order_with_no_readable_answer_is_uncertain_never_refused(answer):
    with pytest.raises(OrderUncertain):
        place(client(answer))


@pytest.mark.parametrize("answer", [
    Reply(400, {"status": "error", "errors": [{"errorCode": "UDAPI1", "message": "bad"}]}),
    Reply(200, {"status": "error"}), Reply(403, None), Reply(429, None),
], ids=["400", "200-error", "403-html", "429"])
def test_a_clear_refusal_is_still_a_refusal(answer):
    with pytest.raises(OrderError):
        place(client(answer))


# ------------------------------------------------ the owner's own position, same contract

@pytest.mark.parametrize("read", ["positions", "positions_checked"])
@pytest.mark.parametrize("flip", [False, True])
def test_only_the_intraday_row_answers_for_the_engines_holding(read, flip):
    rows = [{"instrument_token": "NSE_FO|1", "quantity": 65, "product": "I"},
            {"instrument_token": "NSE_FO|1", "quantity": -130, "product": "D"}]
    held = getattr(client(Reply(200, {"status": "success", "data": rows[::-1] if flip else rows})), read)()
    assert held == {"NSE_FO|1": 65, "NSE_FO|1 [D]": -130}


# ------------------------------------------------ a BUY with an unknown outcome

def lost_buy(tmp_path, reached=True, **kwargs):
    orders = FakeOrders()
    orders.fail_place, orders.record_anyway = OrderUncertain("timed out"), reached
    book, orders.order_book = orders.order_book, lambda: []         # not visible yet
    executor, mail, clock = make(tmp_path, orders=orders, **kwargs)
    enter(executor)
    assert executor.open_trade() is None and executor.book.unknown_entry and not executor.flat()
    return executor, orders, mail, clock, book


def poll(executor, clock, seconds):
    for _ in range(int(seconds // 2)):
        clock.advance(2)
        executor.step()


def test_a_lost_buy_that_filled_is_found_protected_and_managed(tmp_path):
    executor, orders, mail, clock, book = lost_buy(tmp_path)
    orders.order_book = book
    poll(executor, clock, 4)
    trade = executor.open_trade()
    assert trade.filled == 130 and trade.stop_order_id and trade.stop_trigger == 135.0
    assert len(orders.placed("BUY")) == 1 and "ORDER_OUTCOME_UNKNOWN" in executor.book.halted
    assert any("BUY found" in subject for subject, _ in mail)
    close(executor)
    assert orders.held == {} and executor.flat()


def test_a_lost_buy_found_still_open_is_cancelled(tmp_path):
    executor, orders, _, clock, book = lost_buy(tmp_path)
    order = next(iter(orders.orders.values()))
    order.update(status="open", filled=0)
    orders.held.clear()
    orders.order_book = book
    poll(executor, clock, 4)
    assert order["status"] == "cancelled" and executor.flat()
    assert executor.book.trades[0].state == ex.NOT_FILLED


def test_a_lost_buy_that_never_arrived_is_dropped_only_after_enough_clean_reads(tmp_path):
    executor, orders, _, clock, _ = lost_buy(tmp_path, reached=False)
    poll(executor, clock, 40)
    assert executor.book.unknown_entry
    poll(executor, clock, 40)
    assert not executor.book.unknown_entry and executor.flat()
    assert len(orders.placed("BUY")) == 1 and executor.book.halted      # never resent; day stays halted


def test_an_unreadable_order_book_never_proves_a_buy_absent(tmp_path):
    executor, orders, _, clock, _ = lost_buy(tmp_path)

    def down():
        raise OrderUncertain("timed out")
    orders.order_book = down
    poll(executor, clock, 300)
    assert executor.book.unknown_entry


def test_a_lost_buy_survives_a_restart_with_its_real_stop(tmp_path):
    _, orders, _, clock, book = lost_buy(tmp_path)
    orders.order_book = book
    again, _, _ = make(tmp_path, orders=orders)
    again.start(attempts=1)
    trade = again.open_trade()
    assert trade.stop_trigger == 135.0 and trade.note != ex.UNRECORDED_ENTRY and trade.stop_order_id


def test_shutdown_waits_for_and_closes_a_lost_buy(tmp_path):
    executor, orders, _, _, book = lost_buy(tmp_path)
    orders.order_book = book
    assert executor.close_all("ENGINE_SHUTDOWN", 5)
    assert orders.held == {} and executor.flat()


# ------------------------------------------------ the exchange stop

def test_a_refused_stop_is_tried_again_and_reported_once(tmp_path):
    orders = FakeOrders()
    real, refusals = orders.place, [3]

    def place_order(**order):
        if order["order_type"] == "SL" and refusals[0]:
            refusals[0] -= 1
            raise OrderError("HTTP 429")
        return real(**order)
    orders.place = place_order
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    assert not executor.open_trade().stop_order_id
    poll(executor, clock, 40)
    assert executor.open_trade().stop_order_id
    assert sum("NO EXCHANGE STOP" in subject for subject, _ in mail) == 1


def test_a_stop_the_exchange_keeps_rejecting_backs_off_and_halts(tmp_path):
    orders = FakeOrders()
    add = orders._add

    def rejected(*args):
        order_id = add(*args)
        if args[3] == "SL":
            orders.orders[order_id]["status"] = "rejected"
        return order_id
    orders._add = rejected
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    poll(executor, clock, 300)
    assert len(orders.placed("SELL", "SL")) <= 15                       # was one every 2 s
    assert "NO_EXCHANGE_STOP" in executor.book.halted
    assert sum("NO EXCHANGE STOP" in subject for subject, _ in mail) == 1
    close(executor)
    assert orders.held == {}                                            # the exit still works


def test_a_fill_without_a_price_never_looks_like_a_profit(tmp_path):
    orders = FakeOrders()
    status = orders.status
    orders.status = lambda i: (replace(status(i), average_price=0.0) if orders.orders[i]["side"] == "BUY"
                               else status(i))
    executor, _, _ = make(tmp_path, orders=orders)
    executor.premium_source = lambda instrument: 149.0
    enter(executor)
    executor.step()
    assert executor.open_trade().entry_price == 150.0 and not executor.book.done


# ------------------------------------------------ paper engine

def test_a_target_waits_for_a_quote_but_a_stop_does_not():
    from tests.test_positions import SETTINGS, make_position, snapshot
    position = make_position(stop_premium=None)
    beyond = snapshot(spot=position.plan.target1 + 1)
    assert exit_engine.evaluate(position, beyond, None, SETTINGS).action is ExitAction.HOLD
    assert exit_engine.evaluate(position, beyond, 150.0, SETTINGS).action is ExitAction.PARTIAL_EXIT
    below = snapshot(spot=position.plan.stop - 1)
    assert exit_engine.evaluate(position, below, None, SETTINGS).reason is ExitReason.STOP_LOSS


def test_a_reused_process_id_does_not_refuse_the_start(monkeypatch):
    import os
    import subprocess
    if os.name == "nt":
        def tasklist(image):
            return lambda *a, **k: SimpleNamespace(returncode=0, stdout=f'"{image}","4321","Console","1","9 K"\n')
        monkeypatch.setattr(subprocess, "run", tasklist("svchost.exe"))
        assert runner_module._process_alive(4321) is False
        monkeypatch.setattr(subprocess, "run", tasklist("python.exe"))
        assert runner_module._process_alive(4321) is True
    else:
        assert runner_module._process_alive(os.getpid()) is True
        other = subprocess.Popen(["sleep", "30"])
        try:
            assert runner_module._process_alive(other.pid) is False
        finally:
            other.kill()
            other.wait()
