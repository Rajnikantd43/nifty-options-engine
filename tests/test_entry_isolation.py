"""Entry-time account isolation (13 Nov 2026, after rc-.42's first-morning review).

The pre-open gate proves the account was flat at 08:50. Before every new REAL BUY the executor now
re-reads broker positions and working orders and skips the entry unless the account holds nothing
and has nothing working. Read-only: manual positions and orders are never cancelled, modified or
closed, and stops / exits / polling never run the check. No network."""
import json

import pytest

from app.config.settings import Settings
from app.live import executor as ex
from app.live.orders import OrderError, OrderUncertain, UpstoxOrderClient
from tests.test_live_executor import DAY, FakeOrders, close, enter, make, paper

NON_TERMINAL = ["open", "trigger pending", "cancel pending", "modify pending", "put order req received",
                "validation pending", "open pending", "not cancelled", "not modified",
                "after market order req received"]


def events(tmp_path, name=None):
    path = tmp_path / DAY.isoformat() / "live_orders.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [r for r in rows if name is None or r.get("event") == name]


def skipped_reason(tmp_path):
    rows = events(tmp_path, "ENTRY_SKIPPED")
    return rows[-1]["reasons"][0] if rows else ""


ISOLATION_MAIL = "LIVE: real entry skipped: account not isolated"


def untouched(orders):
    return not [c for c in orders.calls if c[0] in ("cancel", "modify")] and not orders.placed("SELL")


def manual_order(orders, status="open", filled=0, tag="", order_id="M1", side="BUY", qty=75):
    orders.orders[order_id] = dict(order_id=order_id, instrument="NSE_FO|999", side=side, qty=qty, type="LIMIT",
                                   price=100.0, trigger=0.0, tag=tag, status=status, filled=filled)


# ------------------------------------------------------------ the gap that was found

def test_a_manual_position_opened_after_a_valid_preopen_pass_blocks_the_entry(tmp_path):
    orders = FakeOrders()
    executor, mail, _ = make(tmp_path, orders=orders, max_lots=1)        # signed same-day PASS
    assert executor.gate_reason() is None                                # the PASS is valid
    orders.held["NSE_FO|999"] = 75                                       # owner trades manually after 08:50
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == []
    assert "not opened by the engine" in skipped_reason(tmp_path)
    assert untouched(orders) and orders.held == {"NSE_FO|999": 75}       # never closed
    assert [s for s, _ in mail].count(ISOLATION_MAIL) == 1


def test_a_manual_working_order_after_a_valid_pass_blocks_the_entry_and_is_never_cancelled(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    manual_order(orders)
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "manual order" in skipped_reason(tmp_path)
    assert untouched(orders) and orders.orders["M1"]["status"] == "open"


@pytest.mark.parametrize("status", NON_TERMINAL)
def test_every_non_terminal_order_state_blocks(tmp_path, status):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    manual_order(orders, status=status)
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "account not isolated" in skipped_reason(tmp_path)


@pytest.mark.parametrize("status", ["complete", "rejected", "cancelled"])
def test_finished_manual_orders_with_no_position_do_not_block(tmp_path, status):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    manual_order(orders, status=status)                                  # e.g. bought and sold earlier
    enter(executor, paper(lots=1))
    assert len(orders.placed("BUY")) == 1


# --------------------------------------------------------- partial fills and races

def test_a_partially_filled_manual_order_still_working_blocks(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    manual_order(orders, status="open", filled=25)
    orders.held["NSE_FO|999"] = 25
    enter(executor, paper(lots=1))
    reason = skipped_reason(tmp_path)
    assert orders.placed("BUY") == [] and "position NSE_FO|999 x25" in reason and "working order M1" in reason


def test_a_partially_filled_then_cancelled_manual_order_leaves_a_position_that_blocks(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    manual_order(orders, status="cancelled", filled=25)
    orders.held["NSE_FO|999"] = 25
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "not opened by the engine" in skipped_reason(tmp_path)


def test_the_engines_own_stop_still_cancelling_blocks_until_the_broker_confirms(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    enter(executor, paper(pid="P1", lots=1))
    close(executor, pid="P1")
    trade = executor.book.trades[0]
    stop_id = next(o["order_id"] for o in orders.orders.values() if o["type"] == "SL")
    assert trade.state == ex.CLOSED and stop_id in trade.orders_seen    # cleared on exit, still known
    orders.orders[stop_id]["status"] = "cancel pending"                 # broker has not caught up
    enter(executor, paper(pid="P2", lots=1))
    assert len(orders.placed("BUY")) == 1 and "engine order still working" in skipped_reason(tmp_path)
    orders.orders[stop_id]["status"] = "cancelled"
    enter(executor, paper(pid="P3", lots=1))
    assert len(orders.placed("BUY")) == 2                                # confirmed: entry allowed


def test_a_position_on_an_instrument_the_record_calls_closed_blocks(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    enter(executor, paper(pid="P1", lots=1))
    close(executor, pid="P1")
    orders.held["NSE_FO|1"] = 65                                         # positions feed lagging
    enter(executor, paper(pid="P2", lots=1))
    assert len(orders.placed("BUY")) == 1 and "engine record says closed" in skipped_reason(tmp_path)


def test_an_engine_tagged_order_missing_from_the_record_blocks_and_is_left_alone(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    manual_order(orders, tag="nifty-ZZZ", order_id="X9")
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "engine-tagged order not in the record" in skipped_reason(tmp_path)
    assert untouched(orders)


# --------------------------------------------------------------- fail closed

@pytest.mark.parametrize("error", [OrderUncertain("GET retrieve-all connection failed"),
                                   OrderError("order book reply malformed"),
                                   RuntimeError("unexpected")])
def test_an_unreadable_broker_state_fails_closed(tmp_path, error):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    orders.state_error = error
    enter(executor, paper(lots=1))
    reason = skipped_reason(tmp_path)
    assert orders.placed("BUY") == [] and ("broker state unavailable" in reason or "check error" in reason)


def test_a_slow_broker_state_read_is_stale_and_fails_closed(tmp_path, monkeypatch):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    monkeypatch.setattr(ex, "BROKER_STATE_MAX_SECONDS", -1.0)           # any read is "too slow"
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "too stale" in skipped_reason(tmp_path)


def test_a_slow_isolation_read_cannot_carry_an_expired_signal_into_a_buy(tmp_path, monkeypatch):
    """Codex 13 Nov: a 27 s-old signal + a 4 s broker read (under the 5 s stale limit) = 31 s, past
    ENTRY_MAX_DELAY_SECONDS (30). The age check must run after the read, so no BUY is placed."""
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    offset = [0.0]
    real = ex.time.monotonic
    monkeypatch.setattr(ex.time, "monotonic", lambda: real() + offset[0])
    inner = orders.broker_state

    def slow_read():
        offset[0] += 4.0
        return inner()
    orders.broker_state = slow_read
    executor.on_entry(paper(lots=1))
    offset[0] += 27.0                                                    # signal already 27 s old
    executor.step()
    assert orders.placed("BUY") == [] and "too old" in skipped_reason(tmp_path)
    assert ("broker_state",) in orders.calls                             # the read did happen first


def test_the_fresh_ask_is_taken_after_the_isolation_read(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    sequence = []
    inner = orders.broker_state
    orders.broker_state = lambda: (sequence.append("broker_state"), inner())[1]
    executor.premium_source = lambda instrument: (sequence.append("ask"), None)[1]
    enter(executor, paper(lots=1))
    assert "broker_state" in sequence and "ask" in sequence
    assert sequence.index("broker_state") < sequence.index("ask")


def test_the_isolation_email_is_sent_once_a_day(tmp_path):
    orders = FakeOrders()
    executor, mail, _ = make(tmp_path, orders=orders, max_lots=1)
    orders.held["NSE_FO|999"] = 75
    for pid in ("P1", "P2", "P3"):
        enter(executor, paper(pid=pid, lots=1))
    assert len(events(tmp_path, "ENTRY_SKIPPED")) == 3
    assert [s for s, _ in mail].count(ISOLATION_MAIL) == 1


# ------------------------------------------- never in the way of protection or exits

def test_an_open_engine_trade_is_still_protected_and_exited_with_manual_activity_present(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders=orders, max_lots=1)
    enter(executor, paper(pid="P1", lots=1))
    trade = executor.book.trades[0]
    assert trade.state == ex.OPEN and trade.stop_order_id                # exchange stop placed
    orders.held["NSE_FO|999"] = 75                                       # owner trades meanwhile
    manual_order(orders)
    for _ in range(3):
        clock.advance(2)
        executor.poll(clock(), 150.0)
    close(executor, pid="P1")
    assert trade.state == ex.CLOSED and len(orders.placed("SELL", "LIMIT")) == 1   # the exit
    assert orders.calls.count(("broker_state",)) == 1                    # only the entry ran it
    assert orders.orders["M1"]["status"] == "open" and orders.held["NSE_FO|999"] == 75


def test_restart_reconciliation_does_not_use_the_isolation_check(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    orders.held["NSE_FO|999"] = 75
    notes = executor.start()
    assert any("not opened by the engine left alone" in n for n in notes)
    assert ("broker_state",) not in orders.calls and not executor.book.halted


def test_dry_run_never_runs_the_isolation_check(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    executor.dry = True
    orders.held["NSE_FO|999"] = 75
    assert executor.isolation_reason() is None and ("broker_state",) not in orders.calls


# ----------------------------------------------------------- allocation unchanged

def test_capital_allocation_still_enforced_on_a_clean_account(tmp_path):
    orders = FakeOrders(funds=10_000_000.0)
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1, capital_allocation=5_000.0)
    enter(executor, paper(lots=1))                                       # 1 lot ~ Rs 9,750 > 5,000
    assert orders.placed("BUY") == [] and "LIVE_CAPITAL_ALLOCATION" in skipped_reason(tmp_path)


def test_manual_exposure_cannot_sit_beside_an_engine_entry_whatever_the_allocation(tmp_path):
    orders = FakeOrders(funds=10_000_000.0)
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1, capital_allocation=10_000_000.0)
    orders.held["NSE_FO|999"] = 75                                       # manual exposure
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "account not isolated" in skipped_reason(tmp_path)


def test_isolation_runs_after_the_preopen_gate_and_live_stop(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, gate=False, max_lots=1)   # no PASS
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and ("broker_state",) not in orders.calls   # gate blocked first


# ------------------------------------------------- strict parsing of the real client

class _Response:
    def __init__(self, payload):
        self.status_code, self.payload = 200, payload

    def json(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Session:
    def __init__(self, positions, book):
        self.proxies, self.answers = {}, {"short-term-positions": positions, "retrieve-all": book}

    def request(self, method, url, **kwargs):
        assert method == "GET"                                           # read-only, always
        return _Response({"status": "success", "data": self.answers[url.rsplit("/", 1)[-1]]})


def client(positions, book):
    c = UpstoxOrderClient(Settings(), session=_Session(positions, book))
    c._headers = lambda: {}
    return c


def pos(token, quantity, product="I", day_buy=0, day_sell=0):
    return {"instrument_token": token, "quantity": quantity, "product": product,
            "day_buy_quantity": day_buy, "day_sell_quantity": day_sell}


def order(order_id, status, token="NSE_FO|1", side="BUY", filled=0, product="I"):
    return {"order_id": order_id, "status": status, "instrument_token": token, "transaction_type": side,
            "filled_quantity": filled, "product": product}


def test_strict_read_parses_a_real_shaped_reply():
    positions = [pos("NSE_FO|1", 0, day_buy=65, day_sell=65),                          # closed today
                 pos("NSE_FO|2", "65", day_buy=65),
                 pos("NSE_FO|3", -75.0, product="D", day_sell=75)]
    book = [order("1", "complete", "NSE_FO|1", "BUY", 65), order("2", "Cancelled", "NSE_FO|1", "SELL", 0),
            order("5", "complete", "NSE_FO|1", "SELL", 65), order("3", "trigger pending", "NSE_FO|2", "SELL"),
            order("4", "open", "NSE_FO|2", "BUY", 65)]
    held, working = client(positions, book).broker_state()
    assert held == {"NSE_FO|2 [I]": 65, "NSE_FO|3 [D]": -75}
    assert [r["order_id"] for r in working] == ["3", "4"]


def test_rows_in_different_products_are_never_netted_to_flat():
    positions = [pos("NSE_FO|2", 65, "I", day_buy=65), pos("NSE_FO|2", -65, "D", day_sell=65)]
    held, _ = client(positions, []).broker_state()
    assert held == {"NSE_FO|2 [I]": 65, "NSE_FO|2 [D]": -65}


@pytest.mark.parametrize("positions,book", [
    ([], [order("1", "complete", "NSE_FO|9", "BUY", 75)]),               # manual fill, no position row yet
    ([pos("NSE_FO|9", 0)], [order("1", "complete", "NSE_FO|9", "BUY", 75)]),   # row present, not updated
    ([pos("NSE_FO|9", 75, day_buy=75)],                                  # bought, the sell not yet seen
     [order("1", "complete", "NSE_FO|9", "BUY", 75), order("2", "complete", "NSE_FO|9", "SELL", 75)]),
    ([pos("NSE_FO|9", 25, day_buy=25)], [order("1", "open", "NSE_FO|9", "BUY", 50)]),   # partial fill lag
])
def test_positions_lagging_the_order_book_are_an_error_never_flat(positions, book):
    with pytest.raises(OrderError, match="positions lag the order book"):
        client(positions, book).broker_state()


def test_a_lagging_positions_feed_skips_the_entry(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    orders.state_error = OrderError("positions lag the order book for NSE_FO|9: filled 75/0, positions show 0/0")
    enter(executor, paper(lots=1))
    assert orders.placed("BUY") == [] and "positions lag the order book" in skipped_reason(tmp_path)


@pytest.mark.parametrize("positions,book", [
    ({}, []),                                                            # positions not a list
    ([{"quantity": 65}], []),                                            # no instrument
    ([{"instrument_token": "NSE_FO|2"}], []),                            # no quantity
    ([pos("NSE_FO|2", "n/a")], []),
    ([pos("NSE_FO|2", 32.5)], []),                                       # not whole
    ([{"instrument_token": "NSE_FO|2", "quantity": 0}], []),             # no day totals: cannot cross-check
    ([pos("NSE_FO|2", 0, day_buy="x")], []),
    (["x"], []),
    ([], {}),                                                            # order book not a list
    ([], [{"order_id": "1"}]),                                           # no status
    ([], [{"status": "open"}]),                                          # no order id
    ([], [{"order_id": "1", "status": "  "}]),
    ([], [order("1", "complete", filled="many")]),
    ([], [order("1", "complete", side="", filled=65)]),                  # a fill with no side
    ([], ["x"]),
])
def test_a_malformed_reply_is_an_error_never_an_empty_account(positions, book):
    with pytest.raises(OrderError):
        client(positions, book).broker_state()
