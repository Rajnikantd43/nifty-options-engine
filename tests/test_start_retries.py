"""23 Nov: broker reads at START are retried, and a connectivity-only halt is re-tested and cleared.

20 Nov: a reboot left the order tunnel down at 09:05; one failed order-book read halted the whole day.
"""
import json

from app.live import executor as ex
from app.live.orders import OrderError, OrderUncertain
from tests.test_live_executor import FakeOrders, enter, make


class Flaky:
    """Fails the first `failures` calls, then delegates."""

    def __init__(self, real, failures, error=OrderUncertain("connection failed")):
        self.real, self.left, self.error, self.calls = real, failures, error, 0

    def __call__(self):
        self.calls += 1
        if self.left > 0:
            self.left -= 1
            raise self.error
        return self.real()


def test_order_book_retried_at_start_then_no_halt(tmp_path):
    orders = FakeOrders()
    flaky = Flaky(orders.order_book, failures=3)
    orders.order_book = flaky
    executor, mail, _ = make(tmp_path, orders)
    slept = []
    executor.sleep = slept.append
    executor.start()
    assert executor.book.halted == ""
    assert flaky.calls == 4
    assert slept == [ex.START_READ_RETRY_SECONDS] * 3
    assert not any("stopped" in s for s, _ in mail)


def test_order_book_down_for_all_attempts_halts_once(tmp_path):
    orders = FakeOrders()
    flaky = Flaky(orders.order_book, failures=10 ** 6, error=OrderError("GET retrieve-all connection failed"))
    orders.order_book = flaky
    executor, mail, _ = make(tmp_path, orders)
    executor.start()
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    assert flaky.calls == ex.START_READ_ATTEMPTS
    assert sum("new entries stopped" in s for s, _ in mail) == 1


def test_positions_retried_at_start(tmp_path):
    orders = FakeOrders()
    flaky = Flaky(orders.positions, failures=2)
    orders.positions = flaky
    executor, _, _ = make(tmp_path, orders)
    executor.start()
    assert executor.book.halted == "" and flaky.calls == 3


def test_restart_clears_a_connectivity_halt_when_reads_work(tmp_path):
    executor, mail, _ = make(tmp_path)
    executor.book.halted = "ORDER_BOOK_UNREADABLE: GET retrieve-all connection failed"
    executor._save()
    notes = executor.start()
    assert executor.book.halted == ""
    assert any("earlier halt cleared" in n for n in notes)
    assert any("resumed" in s for s, _ in mail)


def test_restart_keeps_other_halts(tmp_path):
    executor, _, _ = make(tmp_path)
    executor.book.halted = "STATIC_IP_REJECTED"
    executor.start()
    assert executor.book.halted == "STATIC_IP_REJECTED"


def test_in_session_recovery_is_rate_limited_quiet_and_clears(tmp_path):
    orders = FakeOrders()
    real = orders.order_book
    orders.order_book = Flaky(real, failures=10 ** 6)
    executor, mail, _ = make(tmp_path, orders)
    executor.start()
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    stopped = sum("stopped" in s for s, _ in mail)
    # Still down: re-tested once, re-halted without another email.
    assert executor.recover_connectivity_halt(now=1000.0) is False
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    assert sum("stopped" in s for s, _ in mail) == stopped
    # Inside the 120 s window nothing is tried.
    orders.order_book = real
    assert executor.recover_connectivity_halt(now=1000.0 + ex.HALT_RECOVERY_SECONDS - 1) is False
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    # After the window, the broker is back: cleared.
    assert executor.recover_connectivity_halt(now=1000.0 + ex.HALT_RECOVERY_SECONDS) is True
    assert executor.book.halted == ""


def test_recovery_ignores_non_connectivity_halts(tmp_path):
    executor, _, _ = make(tmp_path)
    executor.halt("POSITION_MISMATCH NIFTY: record 65, broker 130")
    assert executor.recover_connectivity_halt(now=10 ** 6) is False
    assert executor.book.halted.startswith("POSITION_MISMATCH")


def test_recovery_with_open_trade_keeps_it_managed(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    trade = executor.open_trade()
    executor.book.halted = "BROKER_POSITIONS_UNREADABLE: timeout"
    assert executor.recover_connectivity_halt(now=10 ** 6) is True
    assert executor.open_trade() is trade and trade.state == ex.OPEN


# --- Codex rc-.46 review findings -------------------------------------------------------------

def test_safety_halt_during_outage_replaces_and_survives_recovery(tmp_path):
    orders = FakeOrders()
    executor, mail, _ = make(tmp_path, orders)
    executor.halt("ORDER_BOOK_UNREADABLE: order book read failed (OrderError)")
    executor.halt("POSITION_MISMATCH NIFTY: record 65, broker 130")      # safety fault meanwhile
    assert executor.book.halted.startswith("POSITION_MISMATCH")
    assert sum("stopped" in s for s, _ in mail) == 2                    # the safety halt is reported
    assert executor.recover_connectivity_halt(now=10 ** 6) is False
    executor.start()
    assert executor.book.halted.startswith("POSITION_MISMATCH")


def test_halt_stays_saved_until_both_reads_succeed(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    executor.halt("ORDER_BOOK_UNREADABLE: order book read failed (OrderError)")
    orders.positions = Flaky(orders.positions, failures=10 ** 6)      # order book fine, positions down
    executor.start(attempts=1, quiet=True)
    assert executor.book.halted.startswith(ex.CONNECTIVITY_HALTS)
    saved = json.loads(executor.state_path.read_text())
    assert saved["halted"].startswith(ex.CONNECTIVITY_HALTS)


def test_malformed_replies_count_as_unreadable(tmp_path):
    orders = FakeOrders()
    orders.order_book = lambda: {"unexpected": "shape"}
    executor, _, _ = make(tmp_path, orders)
    executor.start(attempts=1)
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    orders2 = FakeOrders()
    orders2.positions = lambda: int("x")                                # ValueError inside the read
    executor2, _, _ = make(tmp_path / "b", orders2)
    executor2.start(attempts=2)
    assert executor2.book.halted.startswith("BROKER_POSITIONS_UNREADABLE")


def test_broker_text_never_reaches_halt_or_mail(tmp_path):
    orders = FakeOrders()
    orders.order_book = Flaky(orders.order_book, failures=10 ** 6, error=OrderError("SECRET broker body 123"))
    executor, mail, _ = make(tmp_path, orders)
    executor.start(attempts=2)
    assert "SECRET" not in executor.book.halted
    assert all("SECRET" not in s + b for s, b in mail)


def test_pending_entry_settled_between_order_book_retries(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    calls = []
    executor._settle_pending = lambda: calls.append(1)
    orders.order_book = Flaky(orders.order_book, failures=2)
    executor.start()
    assert len(calls) >= 2                       # once per wait, before the normal settle


# --- Codex rc-.46 review round 2 --------------------------------------------------------------
import pytest  # noqa: E402

from app.live.orders import UpstoxOrderClient  # noqa: E402


def adapter(reply):
    client = UpstoxOrderClient.__new__(UpstoxOrderClient)
    client._call = lambda method, url, **kw: reply
    return client


@pytest.mark.parametrize("reply", [None, {"a": 1}, [1, 2], ["x"]])
def test_checked_order_book_rejects_malformed(reply):
    with pytest.raises(OrderError):
        adapter(reply).order_book_checked()


@pytest.mark.parametrize("reply", [None, {"a": 1}, [{"quantity": 65}], [{"instrument_token": "X", "quantity": "x"}],
                                   [{"instrument_token": "X", "quantity": 1.5}]])
def test_checked_positions_reject_malformed(reply):
    with pytest.raises(OrderError):
        adapter(reply).positions_checked()


def test_checked_reads_match_tolerant_reads_on_good_replies():
    book = [{"order_id": "1", "status": "complete"}]
    assert adapter(book).order_book_checked() == adapter(book).order_book()
    rows = [{"instrument_token": "NSE_FO|1", "quantity": 65}, {"instrument_token": "NSE_FO|2", "quantity": 0}]
    assert adapter(rows).positions_checked() == adapter(rows).positions() == {"NSE_FO|1": 65}
    assert adapter([]).order_book_checked() == [] and adapter([]).positions_checked() == {}


def test_malformed_reply_through_adapter_never_clears_halt(tmp_path):
    orders = FakeOrders()
    orders.order_book_checked = lambda: adapter({"bad": 1}).order_book_checked()
    executor, _, _ = make(tmp_path, orders)
    executor.halt("ORDER_BOOK_UNREADABLE: order book read failed (OrderError)")
    assert executor.recover_connectivity_halt(now=10 ** 6) is False
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")


def test_restart_with_open_trade_does_not_wait(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    slept = []
    executor.sleep = slept.append
    orders.order_book = Flaky(orders.order_book, failures=10 ** 6)
    executor.start()
    assert slept == []                                    # worker can start at once
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    assert executor.open_trade() is not None              # still managed


def test_static_ip_failure_note_has_no_broker_text(tmp_path):
    orders = FakeOrders()

    def ips():
        raise OrderError("SECRET broker message")
    orders.registered_ips = ips
    executor, mail, _ = make(tmp_path, orders)
    notes = executor.start()
    assert not any("SECRET" in n for n in notes)
    log = executor.log_path.read_text()
    assert "SECRET" not in log


# --- Codex rc-.46 review round 3 --------------------------------------------------------------

@pytest.mark.parametrize("row", [
    {"order_id": "1", "status": "open", "quantity": "abc"},
    {"order_id": "1", "status": "open", "price": float("inf")},
    {"order_id": "", "status": "open"},
    {"order_id": "1", "status": ""},
])
def test_checked_order_book_validates_rows(row):
    with pytest.raises(OrderError):
        adapter([row]).order_book_checked()


@pytest.mark.parametrize("row", [{"instrument_token": "X"}, {"instrument_token": "X", "quantity": None},
                                 {"instrument_token": "X", "quantity": float("nan")},
                                 {"instrument_token": "X", "quantity": float("inf")}])
def test_checked_positions_require_explicit_whole_quantity(row):
    with pytest.raises(OrderError):
        adapter([row]).positions_checked()


def test_explicit_zero_quantity_is_flat():
    assert adapter([{"instrument_token": "X", "quantity": 0}]).positions_checked() == {}


def test_malformed_engine_row_halts_without_crashing_start(tmp_path):
    orders = FakeOrders()
    orders.order_book = lambda: [{"order_id": "99", "tag": "nifty-P9", "status": "open", "quantity": "abc",
                                  "instrument_token": "NSE_FO|1"}]
    executor, _, _ = make(tmp_path, orders)
    notes = executor.start()
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    assert any("unreadable" in n for n in notes)


def test_legacy_halt_text_not_republished_on_recovery(tmp_path):
    executor, mail, _ = make(tmp_path)
    executor.book.halted = "ORDER_BOOK_UNREADABLE: SECRET legacy broker text"
    executor._save()
    notes = executor.start()
    assert executor.book.halted == ""
    assert not any("SECRET" in n for n in notes)
    assert all("SECRET" not in s + b for s, b in mail)
    assert "SECRET" not in executor.log_path.read_text().split("HALT_CLEARED", 1)[1]


# --- Codex rc-.46 review round 4 --------------------------------------------------------------

def test_stray_cancel_failure_keeps_broker_text_out(tmp_path):
    orders = FakeOrders()
    orders.orders["77"] = {"order_id": "77", "tag": "stop1-PX", "side": "SELL", "status": "trigger pending",
                           "instrument": "NSE_FO|1", "qty": 65, "filled": 0, "price": 90.0}

    def cancel(order_id):
        raise OrderError("SECRET upstream cancel text")
    orders.cancel = cancel
    executor, mail, _ = make(tmp_path, orders)
    notes = executor.start()
    assert executor.book.halted.startswith("STRAY_ORDER_NOT_CANCELLED 77")
    for text in (executor.book.halted, executor.state_path.read_text(), executor.log_path.read_text(),
                 " ".join(notes), " ".join(s + b for s, b in mail)):
        assert "SECRET" not in text
    assert not any("77 cancelled" in n for n in notes)


def test_failed_recovery_does_not_republish_legacy_text(tmp_path):
    orders = FakeOrders()
    orders.order_book = Flaky(orders.order_book, failures=10 ** 6)
    executor, mail, _ = make(tmp_path, orders)
    executor.book.halted = "ORDER_BOOK_UNREADABLE: SECRET legacy broker text"
    executor._save()
    assert executor.recover_connectivity_halt(now=10 ** 6) is False
    assert executor.book.halted.startswith("ORDER_BOOK_UNREADABLE")
    for text in (executor.book.halted, executor.state_path.read_text(), executor.log_path.read_text(),
                 " ".join(s + b for s, b in mail)):
        assert "SECRET" not in text


# --- Codex rc-.46 review round 5 --------------------------------------------------------------

def test_reconciled_flag_tracks_this_start_not_the_latched_halt(tmp_path):
    orders = FakeOrders()
    orders.ips = False                                       # latches NO_STATIC_IP_REGISTERED first
    orders.order_book = Flaky(orders.order_book, failures=10 ** 6)
    executor, _, _ = make(tmp_path, orders)
    executor.start(attempts=1)
    assert executor.book.halted.startswith("NO_STATIC_IP")
    assert executor.reconciled is False
    executor2, _, _ = make(tmp_path / "ok")
    executor2.start()
    assert executor2.reconciled is True


def test_retries_stop_once_exposure_is_known(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    slept = []
    executor.sleep = slept.append
    orders.positions = Flaky(orders.positions, failures=10 ** 6)
    executor._exposed = lambda: True                         # e.g. an adopted fill being closed
    executor.start(attempts=9)
    assert slept == [] and executor.book.halted.startswith("BROKER_POSITIONS_UNREADABLE")


def test_malformed_static_ip_reply_does_not_abort_start(tmp_path):
    orders = FakeOrders()

    def ips():
        raise AttributeError("'list' object has no attribute 'get'")
    orders.registered_ips = ips
    executor, _, _ = make(tmp_path, orders)
    notes = executor.start()
    assert any("static IP check failed (AttributeError)" in n for n in notes)
    assert executor.reconciled is True


# --- Codex rc-.46 review round 6 --------------------------------------------------------------

def test_recovery_latches_an_unexplained_mismatch(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    trade = executor.open_trade()
    executor.book.halted = "ORDER_BOOK_UNREADABLE"
    orders.held[trade.instrument] = trade.remaining + 65                  # nothing explains this
    assert executor.recover_connectivity_halt(now=10 ** 6) is False
    assert executor.book.halted.startswith("POSITION_MISMATCH")
    orders.held[trade.instrument] = trade.remaining                       # later match cannot clear it
    assert executor.recover_connectivity_halt(now=10 ** 7) is False
    assert executor.book.halted.startswith("POSITION_MISMATCH")


def test_recovery_mismatch_explained_by_fill_stays_recoverable(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    trade = executor.open_trade()
    executor.book.halted = "ORDER_BOOK_UNREADABLE"
    orders.held[trade.instrument] = trade.remaining + 65
    executor._explained_by_fill = lambda t: True
    assert executor.recover_connectivity_halt(now=10 ** 6) is False
    assert executor.book.halted == "ORDER_BOOK_UNREADABLE"


def test_readable_broker_position_stops_the_long_wait(tmp_path):
    orders = FakeOrders()
    orders.held["NSE_FO|9"] = 65                                          # crash-time unrecorded fill
    orders.order_book = Flaky(orders.order_book, failures=10 ** 6)
    executor, _, _ = make(tmp_path, orders)
    slept = []
    executor.sleep = slept.append
    executor.start()
    assert slept == []


def test_unreadable_positions_keep_the_wait(tmp_path):
    orders = FakeOrders()
    orders.order_book = Flaky(orders.order_book, failures=3)
    orders.positions = Flaky(orders.positions, failures=1)                # probe fails once, then OK
    executor, _, _ = make(tmp_path, orders)
    slept = []
    executor.sleep = slept.append
    executor.start()
    assert len(slept) == 3 and executor.book.halted == ""


def test_malformed_status_reply_does_not_abort_start(tmp_path):
    executor, _, _ = make(tmp_path)

    def broken(trade, force=False):
        raise ValueError("bad quantity")
    executor._settle_entry = broken
    executor.book.trades.append(ex.LiveTrade(paper_id="P1", instrument="NSE_FO|1", symbol="X", lots=1,
                                             quantity=65, entry_order_id="1", entry_limit=100.0,
                                             stop_trigger=90.0, placed_at="2026-11-23T10:00:00+05:30"))
    executor.start()                                          # must not raise
    assert executor.reconciled is False
    assert executor.book.trades[0].state == ex.PENDING_ENTRY


# --- Codex rc-.46 review round 8 --------------------------------------------------------------

def test_recovery_fill_check_places_no_orders(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    trade = executor.open_trade()
    before = len(orders.calls)
    orders.held[trade.instrument] = trade.remaining - 1 if trade.remaining > 1 else 0
    executor._explained_by_fill(trade)
    assert not any(c[0] == "place" for c in orders.calls[before:])


def test_failed_stray_cancel_marks_reconciliation_incomplete(tmp_path):
    orders = FakeOrders()
    orders.orders["77"] = {"order_id": "77", "tag": "exit1-PX", "side": "SELL", "status": "open",
                           "instrument": "NSE_FO|1", "qty": 65, "filled": 0, "price": 90.0}

    def cancel(order_id):
        raise OrderError("down")
    orders.cancel = cancel
    executor, _, _ = make(tmp_path, orders)
    executor.start()
    assert executor.reconciled is False


def test_unresolved_pending_entry_keeps_halt_and_not_reconciled(tmp_path):
    executor, mail, _ = make(tmp_path)
    executor._settle_entry = lambda trade, force=False: None          # status read failed: stays pending
    executor.book.trades.append(ex.LiveTrade(paper_id="P1", instrument="NSE_FO|1", symbol="X", lots=1,
                                             quantity=65, entry_order_id="1", entry_limit=100.0,
                                             stop_trigger=90.0, placed_at="2026-11-23T10:00:00+05:30"))
    executor.book.halted = "ORDER_BOOK_UNREADABLE"
    executor.start()
    assert executor.reconciled is False
    assert executor.book.halted == "ORDER_BOOK_UNREADABLE"
    assert not any("resumed" in s for s, _ in mail)
