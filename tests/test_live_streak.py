"""rc-.47 (23 Nov): a paper trade whose real entry was never placed must not count toward
the consecutive-loss streak while trading live. On 23 Nov the 11:20 PUT was skipped live
(account not isolated) yet its paper loss locked the engine out from 13:05.
Fake broker only; no network, no orders."""
from datetime import timedelta
from types import SimpleNamespace

from app.live import executor as ex
from app.live.orders import OrderError
from app.risk.risk_engine import DayState
from tests.test_hardening import ist
from tests.test_live_executor import FakeOrders, dry, enter, make


# ------------------------------------------------------------------ executor record

def test_skipped_entry_is_unfilled_and_survives_a_restart(tmp_path):
    executor, _, _ = make(tmp_path, orders=FakeOrders(funds=5_000))
    enter(executor)
    assert executor.orders.placed() == []
    assert executor.live_unfilled("P1")
    again, _, _ = make(tmp_path, orders=FakeOrders())
    assert again.book.skipped == ["P1"] and again.live_unfilled("P1")


def test_filled_entry_counts(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    assert executor.open_trade().state == ex.OPEN
    assert not executor.live_unfilled("P1")


def test_buy_that_ends_unfilled_still_counts(tmp_path):
    """Codex rc-.47 round 2: a terminal reply may not prove zero fill; only pre-send skips are exempt."""
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    assert not executor.live_unfilled("P1")          # still pending: counts (conservative)
    clock.advance(25)
    executor.step()
    assert executor.book.trades[0].state == ex.NOT_FILLED
    assert not executor.live_unfilled("P1")


def test_rejected_entry_still_counts(tmp_path):
    """Codex rc-.47 round 2: an OrderError on placement can hide an accepted order."""
    orders = FakeOrders()
    orders.fail_place = OrderError("HTTP 400 insufficient margin")
    executor, _, _ = make(tmp_path, orders=orders)
    enter(executor)
    assert executor.book.trades == [] and not executor.live_unfilled("P1")
    assert executor.book.skipped == []


def test_unknown_id_and_dry_run_count(tmp_path):
    executor, _, _ = make(tmp_path)
    assert not executor.live_unfilled("NEVER_SEEN") and not executor.live_unfilled("")
    paper_run = dry(tmp_path / "dry")[0]
    paper_run.book.skipped.append("P9")
    assert not paper_run.live_unfilled("P9")         # paper mode keeps today's behaviour


def test_damaged_skipped_field_keeps_the_trades_and_halts(tmp_path):
    """Codex rc-.47 round 6: a bad skip list must not erase the live ledger."""
    import json
    executor, _, _ = make(tmp_path)
    enter(executor)                                   # a real open trade with its exchange stop
    raw = json.loads(executor.state_path.read_text(encoding="utf-8"))
    raw["skipped"] = "P1"
    executor.state_path.write_text(json.dumps(raw), encoding="utf-8")
    again, _, _ = make(tmp_path)
    assert again.book.halted.startswith("STATE_UNREADABLE")
    assert len(again.book.trades) == 1 and again.book.trades[0].state == ex.OPEN
    assert again.book.trades[0].stop_order_id == executor.book.trades[0].stop_order_id
    assert again.book.skipped == [] and not again.live_unfilled("P1")


# ------------------------------------------------------------------ risk counters

def test_unfilled_trade_keeps_the_ledger_but_not_the_streak():
    state = DayState(day=ist(9, 0).date())
    state.record_trade(-900.0, ist(9, 36))
    state.record_trade(-1_300.0, ist(11, 28), streak=False)
    assert state.trades_taken == 2 and state.realised_pnl == -2_200.0
    assert state.consecutive_losses == 1 and state.last_loss_at == ist(9, 36)
    state.record_trade(500.0, ist(12, 0), streak=False)
    assert state.consecutive_losses == 1              # a skipped win does not reset it either
    state.record_trade(-100.0, ist(13, 0))
    assert state.consecutive_losses == 2


# ------------------------------------------------------------------ engine + recovery

def _losing_trade(tmp_path, unfilled):
    from tests.test_engine import inputs_for, make_engine, uptrend_candles
    engine, _, journal = make_engine(tmp_path)
    engine.live = SimpleNamespace(on_entry=lambda *a: None, on_exit=lambda *a: None,
                                  live_unfilled=unfilled)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert engine.position is not None
    position_id = engine.position.position_id
    stop = engine.position.plan.stop
    engine.monitor_price(result.snapshot.timestamp + timedelta(seconds=1), stop - 1, None)
    assert engine.position is None and engine.closed_positions[-1].total_pnl < 0
    return engine, journal, position_id


def test_engine_skips_the_streak_for_a_trade_never_placed_live(tmp_path):
    seen = []
    engine, journal, position_id = _losing_trade(tmp_path, lambda pid: seen.append(pid) or True)
    assert seen == [position_id]
    assert engine.risk.state.consecutive_losses == 0 and engine.risk.state.last_loss_at is None
    assert engine.risk.state.trades_taken == 1

    from app.storage.journal import recover
    restored = recover(engine.settings, journal.store, live_unfilled=lambda pid: pid == position_id)
    assert restored.day_state.consecutive_losses == 0 and restored.day_state.trades_taken == 1
    plain = recover(engine.settings, journal.store)
    assert plain.day_state.consecutive_losses == 1   # without the live record: counted as before


def test_engine_counts_the_streak_when_the_live_check_fails(tmp_path):
    def broken(_pid):
        raise RuntimeError("record unreadable")
    engine, journal, _ = _losing_trade(tmp_path, broken)
    assert engine.risk.state.consecutive_losses == 1

    from app.storage.journal import recover
    assert recover(engine.settings, journal.store, live_unfilled=broken).day_state.consecutive_losses == 1


def test_engine_counts_the_streak_for_a_filled_trade(tmp_path):
    engine, _, _ = _losing_trade(tmp_path, lambda pid: False)
    assert engine.risk.state.consecutive_losses == 1


def test_streak_lookup_never_waits_for_the_broker_lock(tmp_path):
    """Codex rc-.47 HIGH: the paper exit must not block behind the live worker's broker I/O."""
    import threading
    executor, _, _ = make(tmp_path, orders=FakeOrders(funds=5_000))
    enter(executor)
    held, release = threading.Event(), threading.Event()

    def worker():
        with executor.lock:
            held.set()
            release.wait(5)
    thread = threading.Thread(target=worker)
    thread.start()
    held.wait(5)
    answers = []
    reader = threading.Thread(target=lambda: answers.append(executor.live_unfilled("P1")))
    reader.start()
    reader.join(1.0)
    release.set()
    thread.join(5)
    assert answers == [True]


def test_funds_read_failure_logs_the_error_class_only(tmp_path):
    import json
    orders = FakeOrders()
    orders.available_funds = lambda: (_ for _ in ()).throw(OrderError("HTTP 500 broker says: secret detail"))
    executor, _, _ = make(tmp_path, orders=orders)
    enter(executor)
    log = executor.log_path.read_text(encoding="utf-8")
    assert "secret detail" not in log
    rows = [json.loads(line) for line in log.splitlines()]
    assert any(r["event"] == "ENTRY_SKIPPED" and r["reasons"] == ["funds unknown: OrderError"] for r in rows)
    assert executor.live_unfilled("P1")


def test_damaged_skip_list_replaces_a_recoverable_halt_so_start_cannot_clear_it(tmp_path):
    """Codex rc-.47 round 7: a connectivity halt is cleared by START; a damaged record must latch."""
    import json
    executor, _, _ = make(tmp_path)
    executor.state_path.parent.mkdir(parents=True, exist_ok=True)
    executor.state_path.write_text(json.dumps({"day": "x", "trades": [], "skipped": {"bad": 1},
                                               "halted": "ORDER_BOOK_UNREADABLE"}), encoding="utf-8")
    again, _, _ = make(tmp_path)
    assert again.book.halted == "STATE_UNREADABLE: skipped"
    again.start()
    assert again.book.halted.startswith("STATE_UNREADABLE")
