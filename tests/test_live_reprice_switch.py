"""rc-.41: LIVE_ENTRY_REPRICE_ENABLED is an explicit, fail-closed switch for entry repricing.

With the switch OFF (the default) no entry is ever modified, whatever the quotes, fills, broker
answers, restarts or LIVE_STOP do, and everything else (initial entry, fill detection, cancel,
exchange stop, exits, day limits, reconciliation) behaves exactly as before. Every test below
installs a modify trap: any modify call fails the test immediately.
"""
from datetime import timedelta

import pytest

from app.config.settings import ConfigurationError, load_settings
from app.live import executor as ex
from app.live.orders import OrderError, OrderUncertain
from tests.test_live_executor import FakeOrders, close, enter, make, paper


class ModifyTrap(FakeOrders):
    def modify(self, order_id, **kwargs):
        raise AssertionError(f"MODIFY SENT with repricing disabled: {order_id} {kwargs}")


def off(tmp_path, orders=None, **live):
    orders = orders or ModifyTrap()
    executor, mail, clock = make(tmp_path, orders=orders, max_lots=1, **live)
    assert executor.cfg.entry_reprice_enabled is False
    return executor, orders, clock


def run_for(executor, clock, seconds, step=2.0):
    for _ in range(int(seconds / step)):
        clock.advance(step)
        executor.step()


# ------------------------------------------------------------------ setting

def test_switch_defaults_to_false_when_absent_or_empty():
    assert load_settings(environ={}).live.entry_reprice_enabled is False
    assert load_settings(environ={"LIVE_ENTRY_REPRICE_ENABLED": ""}).live.entry_reprice_enabled is False
    from app.config.settings import LiveConfig
    assert LiveConfig().entry_reprice_enabled is False


@pytest.mark.parametrize("raw, expected", [("true", True), ("TRUE", True), ("1", True), ("on", True),
                                           ("false", False), ("0", False), ("off", False), ("no", False)])
def test_switch_accepts_only_explicit_booleans(raw, expected):
    assert load_settings(environ={"LIVE_ENTRY_REPRICE_ENABLED": raw}).live.entry_reprice_enabled is expected


@pytest.mark.parametrize("raw", ["enabled", "maybe", "2", "tru", "False!"])
def test_ambiguous_switch_value_refuses_to_start(raw):
    with pytest.raises(ConfigurationError):
        load_settings(environ={"LIVE_ENTRY_REPRICE_ENABLED": raw})


# ------------------------------------------------------------------ initial ask vs signal ask

@pytest.mark.parametrize("ask_at_send, expect_placed", [(149.50, 149.50), (150.00, 150.00), (150.40, 150.40)])
def test_off_never_modifies_whatever_the_initial_ask(tmp_path, ask_at_send, expect_placed):
    """Below / equal / above (inside the 1.5% cap) the signal ask 150.00. The 12 Nov FAIL case was
    'below': with the switch off it is placed at the fresh ask and never moved. Above the cap is
    skipped (test_off_ask_above_the_cap_is_skipped_exactly_as_in_rc39)."""
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, clock = off(tmp_path, orders)
    quote = {"ask": ask_at_send}
    executor.quote_source = lambda instrument, side: quote["ask"]
    enter(executor, paper(lots=1, ask=150.0))
    assert [c[4] for c in orders.placed("BUY")] == [expect_placed]
    quote["ask"] = 151.9                                    # the market runs up inside the cap
    run_for(executor, clock, 40)
    trade = executor.book.trades[0]
    assert trade.state == ex.NOT_FILLED and trade.reprices == 0 and trade.entry_limit == expect_placed
    assert ("cancel", "O1") in orders.calls


def test_off_ask_above_the_cap_is_skipped_exactly_as_in_rc39(tmp_path):
    executor, orders, _ = off(tmp_path)
    executor.quote_source = lambda instrument, side: 153.0  # above 150 + 1.5%
    enter(executor, paper(lots=1, ask=150.0))
    assert orders.placed() == [] and executor.book.trades == []


def test_off_cancels_at_the_plain_entry_timeout(tmp_path):
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, clock = off(tmp_path, orders)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor, paper(lots=1))
    run_for(executor, clock, executor.cfg.entry_timeout_seconds - 2)
    assert ("cancel", "O1") not in orders.calls
    run_for(executor, clock, 4)
    assert ("cancel", "O1") in orders.calls                  # timeout not extended by any reprice


def test_reprice_function_itself_refuses_when_off(tmp_path):
    """Defence in depth: even a direct call cannot send a modify."""
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, _ = off(tmp_path, orders)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor, paper(lots=1))
    executor._reprice_entry(executor.book.trades[0])
    assert executor.book.trades[0].reprices == 0


# ------------------------------------------------------------------ fills, races, unknowns

def test_off_partial_fill_is_protected_for_the_filled_units(tmp_path):
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, clock = off(tmp_path, orders)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor, paper(lots=1))
    o = orders.orders["O1"]
    o["filled"] = 25
    orders._hold(o["instrument"], "BUY", 25)
    run_for(executor, clock, 30)
    trade = executor.book.trades[0]
    assert trade.state == ex.OPEN and trade.remaining == 25
    assert orders.placed("SELL", "SL")[-1][3] == 25


def test_off_fill_racing_the_cancel_is_found_and_protected(tmp_path):
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, clock = off(tmp_path, orders)
    enter(executor, paper(lots=1))

    def cancel(order_id):
        orders.calls.append(("cancel", order_id))
        o = orders.orders[order_id]
        if o["side"] == "BUY":
            o.update(status="complete", filled=o["qty"])         # filled instead of cancelled
            orders._hold(o["instrument"], "BUY", o["qty"])
    orders.cancel = cancel
    run_for(executor, clock, 30)
    trade = executor.book.trades[0]
    assert trade.state == ex.OPEN and trade.stop_order_id and not executor.book.halted


def test_off_unknown_status_never_assumes_and_never_modifies(tmp_path):
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, clock = off(tmp_path, orders)
    enter(executor, paper(lots=1))
    real_status = orders.status
    failing = {"n": 5}

    def status(order_id):
        if failing["n"]:
            failing["n"] -= 1
            raise OrderUncertain("status timed out")
        return real_status(order_id)
    orders.status = status
    run_for(executor, clock, 40)
    events = [line for line in executor.log_path.read_text(encoding="utf-8").splitlines() if "STATUS_UNKNOWN" in line]
    assert events and executor.book.trades[0].state == ex.NOT_FILLED


def test_off_unconfirmed_cancel_halts_and_later_fill_is_protected(tmp_path):
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, clock = off(tmp_path, orders)
    enter(executor, paper(lots=1))
    orders.cancel = lambda order_id: orders.calls.append(("cancel", order_id))     # never takes effect
    run_for(executor, clock, 30)
    assert "ENTRY_CANCEL_UNCONFIRMED" in executor.book.halted
    o = orders.orders["O1"]
    o.update(status="complete", filled=o["qty"])
    orders._hold(o["instrument"], "BUY", o["qty"])
    run_for(executor, clock, 4)                              # keeps checking; never modifies
    assert executor.book.trades[0].state == ex.OPEN and executor.book.trades[0].stop_order_id


def test_off_uncertain_place_is_resolved_by_tag_without_modify(tmp_path):
    orders = ModifyTrap()
    orders.fail_place = OrderUncertain("place timed out")
    orders.record_anyway = True
    executor, _, _ = off(tmp_path, orders)
    enter(executor, paper(lots=1))
    assert executor.book.trades and executor.book.trades[0].entry_order_id == "O1"


# ------------------------------------------------------------------ restart, LIVE_STOP, stops, exits

def test_off_restart_settles_a_pending_entry_without_modify(tmp_path):
    orders = ModifyTrap()
    orders.buy_fills = False
    executor, _, _ = off(tmp_path, orders)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor, paper(lots=1))
    again, _, _ = off(tmp_path, orders)
    again.quote_source = lambda instrument, side: 151.5
    again.start()
    assert again.book.trades[0].state == ex.NOT_FILLED and ("cancel", "O1") in orders.calls


def test_off_restart_resumes_an_open_position_without_modify(tmp_path):
    orders = ModifyTrap()
    executor, _, _ = off(tmp_path, orders)
    enter(executor, paper(lots=1))
    again, _, _ = off(tmp_path, orders)
    notes = again.start()
    assert any("resumed" in n for n in notes) and again.open_trade() is not None


def test_off_live_stop_blocks_entries_and_keeps_protection(tmp_path):
    orders = ModifyTrap()
    executor, _, _ = off(tmp_path, orders)
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    stop_id = trade.stop_order_id
    (tmp_path / "LIVE_STOP").write_text("", encoding="utf-8")
    enter(executor, paper(pid="P2", lots=1))
    assert len(orders.placed("BUY")) == 1
    close(executor, exit_premium=160.0)
    assert trade.state == ex.CLOSED and ("cancel", stop_id) in orders.calls


def test_off_stop_and_exit_paths_are_unchanged(tmp_path):
    orders = ModifyTrap()
    executor, _, _ = off(tmp_path, orders)
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    assert trade.state == ex.OPEN and orders.placed("SELL", "SL")          # exchange stop at once
    close(executor, exit_premium=160.0)
    sells = orders.placed("SELL", "LIMIT")
    assert trade.state == ex.CLOSED and sells and sells[-1][3] == 65


def test_off_day_loss_limit_still_closes(tmp_path):
    orders = ModifyTrap()
    executor, _, _ = off(tmp_path, orders, day_loss_limit=1_500)
    enter(executor, paper(lots=1, stop=140.0))
    executor.poll(executor.clock(), 125.0)
    assert "DAY_LOSS_LIMIT" in executor.book.done and executor.open_trade() is None


# ------------------------------------------------------------------ ON preserves rc-.39 exactly

def test_on_reprices_exactly_as_rc39(tmp_path):
    orders = FakeOrders()
    orders.buy_fills, orders.fill_at_or_above = False, 151.50
    executor, _, clock = make(tmp_path, orders=orders, max_lots=1, entry_reprice_enabled=True)
    quote = {"ask": 150.0}
    executor.quote_source = lambda instrument, side: quote["ask"]
    enter(executor, paper(lots=1))
    quote["ask"] = 151.45
    clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.step()
    quote["ask"] = 156.0
    clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.step()
    executor.step()
    trade = executor.book.trades[0]
    assert [c for c in orders.calls if c[0] == "modify"] == [("modify", "O1", 151.45), ("modify", "O1", 152.25)]
    assert trade.state == ex.OPEN and trade.reprices == 2


def test_on_below_signal_case_is_the_known_rc39_behaviour(tmp_path):
    """Documents why the switch exists: with repricing ON an entry sent below the signal ask can
    be modified up to its cap (the 12 Nov finding)."""
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, max_lots=1, entry_reprice_enabled=True,
                              entry_max_slippage_percent=0.0)
    quote = {"ask": 149.5}
    executor.quote_source = lambda instrument, side: quote["ask"]
    enter(executor, paper(lots=1, ask=150.0))
    quote["ask"] = 151.0
    clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.step()
    assert ("modify", "O1", 150.0) in orders.calls
