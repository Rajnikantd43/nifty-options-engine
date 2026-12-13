"""Integration regressions found in the October audit. Entirely offline."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.config.settings import Settings
from app.market_data.data_health import HealthMonitor
from app.market_data.market_state import MarketState
from app.market_data.models import FeedState, Tick
from app.storage.csv_store import CsvStore
from app.storage.journal import Journal
from tests.conftest import ist
from tests.test_storage import healthy_args


def test_tick_sealed_candle_is_journalled_exactly_once(settings):
    state = MarketState(settings)
    key = settings.instruments.underlying_key
    state.on_tick(Tick(key, ist(9, 15), 24000))
    state.on_tick(Tick(key, ist(9, 20), 24010))
    assert state.close_due_candles(ist(9, 20, 2)) == []
    store = CsvStore(settings, ist(9, 20).date())
    journal = Journal(settings, store)
    assert journal.prepare()
    assert journal.write_candles(state.closed_candles(), 5)
    assert journal.write_candles(state.closed_candles(), 5)
    restarted = Journal(settings, store)
    assert restarted.write_candles(state.closed_candles(), 5)
    assert store.row_count("candles_5m.csv") == 1


def test_shutdown_does_not_publish_a_partial_bar(monkeypatch):
    state = MarketState(Settings())
    state.on_tick(Tick("NSE_INDEX|Nifty 50", ist(9, 16), 24000))
    monkeypatch.setattr("app.market_data.market_state.now_ist", lambda: ist(9, 17))
    assert state.flush_candles() == []
    assert state.forming_candle().closed is False


@pytest.mark.parametrize("overrides", [
    {"underlying_updated_at": ist(11, 36)},
    {"option_chain_updated_at": ist(11, 36)},
    {"reference": ist(11, 40)},
    {"market_open": False},
])
def test_unusable_input_blocks_entries(overrides):
    report = HealthMonitor(Settings()).report(**healthy_args(**overrides))
    assert not report.may_signal


def test_storage_failure_latches_unhealthy(settings):
    journal = Journal(settings, CsvStore(settings))
    journal.store.append = Mock(return_value=False)
    candle = healthy_args()["last_closed_candle"]
    assert not journal.write_candles([candle], 5)
    assert not journal.healthy


def test_resampling_rejects_duplicate_minutes(make_candle):
    from app.market_data.candle_builder import resample
    bars = [make_candle(m, 10, 12, 9, 11, interval=1) for m in (15, 16, 16, 18, 19)]
    assert resample(bars, 5) == []


@pytest.mark.parametrize("values", [
    (10, float("inf"), 9, 11), (10, 12, 9, float("nan")), (10, 9, 8, 11),
])
def test_bad_historical_ohlc_is_rejected(values):
    from app.market_data.candle_builder import candles_from_rows
    assert candles_from_rows("K", 5, [[ist(9, 15).isoformat(), *values, 0]]) == []


def test_position_recovery_preserves_trail_and_partial_quantity(settings):
    from tests.test_positions import make_position
    from app.storage.journal import recover
    position = make_position()
    position.trailing_stop = 24880.0
    position.partial_exit_done = True
    position.remaining_quantity = position.quantity // 2
    position.partial_pnl = 250.0
    journal = Journal(settings, CsvStore(settings, position.opened_at.date()))
    journal.prepare()
    journal.write_paper_trade(position)
    state = recover(settings, journal.store)
    assert not state.recovery_error
    assert state.open_position == position


def test_legacy_open_position_blocks_instead_of_guessing(settings):
    from tests.test_positions import make_position
    from app.storage.journal import recover, paper_trade_row
    journal = Journal(settings, CsvStore(settings))
    journal.prepare()
    journal.store.append_one("paper_trades.csv", paper_trade_row(make_position()))
    assert recover(settings, journal.store).recovery_error


def test_runner_adopts_recovered_position(settings):
    from app.engine.runner import Runner
    from tests.test_positions import make_position
    runner = Runner(settings, Mock())
    runner.journal.prepare()
    position = make_position()
    runner.journal.write_paper_trade(position)
    runner.recover_state()
    assert runner.engine.position == position


def test_intrabar_hard_stop_uses_same_engine_and_never_opens_entry(tmp_path):
    from tests.test_engine import make_engine, uptrend_candles, inputs_for
    engine, _, _ = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert engine.position is not None
    stop = engine.position.stop_premium
    event = engine.monitor_price(result.snapshot.timestamp + timedelta(seconds=10),
                                 result.snapshot.spot, stop - 1)
    assert event is not None
    assert engine.position is None
    assert engine.risk.state.trades_taken == 1
    assert engine.monitor_price(result.snapshot.timestamp + timedelta(seconds=11),
                                result.snapshot.spot, stop - 1) is None


def test_single_lot_target_completes_risk_bookkeeping(tmp_path, monkeypatch):
    from tests.test_engine import make_engine, uptrend_candles, inputs_for
    from app.market_data.models import ExitAction, ExitReason, ExitDecision
    engine, _, _ = make_engine(tmp_path)
    inputs = inputs_for(uptrend_candles())
    result = engine.run_cycle(inputs)
    position = engine.position
    assert position is not None
    position.quantity = position.remaining_quantity = 75
    position.lots = 1
    monkeypatch.setattr("app.engine.analysis_engine.exit_engine.evaluate", lambda *a:
                        ExitDecision(ExitAction.PARTIAL_EXIT, ExitReason.TARGET, fraction=0.5))
    engine.run_cycle(inputs)
    assert engine.position is None
    assert engine.risk.state.trades_taken == 1


def test_empty_csv_header_is_repaired(settings):
    store = CsvStore(settings)
    store.root.mkdir(parents=True)
    store.path("system_events.csv").touch()
    assert store.log_event("INFO", "test", "ok")
    assert store.read("system_events.csv")[0]["event"] == "ok"


def test_os_lock_excludes_second_runner_and_releases(tmp_path):
    from app.utils.session_lock import SessionLock
    first = SessionLock(tmp_path / "session.lock")
    second = SessionLock(tmp_path / "session.lock")
    try:
        assert first.acquire()
        assert not second.acquire()
        first.release()
        assert second.acquire()
    finally:
        first.release()
        second.release()


def test_configured_holiday_blocks_broker_open_session():
    from app.config.settings import RiskConfig
    from app.market_data.session import MarketCalendar
    from tests.test_storage import FakeCalendarClient
    moment = ist(11, 0)
    settings = Settings(risk=RiskConfig(exchange_holidays=(moment.date().isoformat(),)))
    assert not MarketCalendar(settings, FakeCalendarClient()).is_open(moment)


def test_replay_input_round_trip_contains_no_secrets(tmp_path):
    from app.replay.recorded_inputs import encode, decode
    from app.market_data.models import AIDecision
    from tests.test_engine import inputs_for, uptrend_candles
    inputs = inputs_for(uptrend_candles())
    settings = Settings(upstox_access_token="private-value-not-for-journal")
    text = encode(inputs, settings, 65, AIDecision())
    assert "private-value-not-for-journal" not in text
    restored, saved, lot, ai, enabled = decode(text, settings, inputs.closed_candles)
    assert restored == inputs
    assert lot == 65
    assert saved.strategy == settings.strategy


def test_holiday_label_does_not_close_an_explicitly_open_exchange():
    from app.market_data.session import MarketCalendar
    from tests.test_storage import FakeCalendarClient
    moment = ist(11, 0)
    client = FakeCalendarClient(holidays=[{
        "date": moment.date().isoformat(), "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["MCX"], "open_exchanges": [{"exchange": "NSE"}],
    }])
    assert MarketCalendar(Settings(), client).is_open(moment)


def test_sizing_uses_ask_and_cannot_exceed_cash():
    from app.config.settings import RiskConfig
    from app.risk.risk_engine import RiskEngine
    from tests.test_risk import good_contract, technical, structure, levels, SPOT
    from app.risk.risk_engine import build_entry_plan
    from app.market_data.models import Direction
    settings = Settings(risk=RiskConfig(paper_capital=10000,
                        max_risk_per_trade_percent=20, max_daily_loss_percent=25))
    risk = RiskEngine(settings)
    contract = good_contract(ask_price=150)
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(), levels(), settings)
    assert plan is not None
    quantity, lots, amount, stop = risk.size_position(contract, plan)
    assert quantity * 150 <= settings.risk.paper_capital
    assert amount <= settings.risk.max_loss_per_trade


def test_future_chain_is_not_used_even_if_caller_claims_health(tmp_path):
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    engine, _, _ = make_engine(tmp_path)
    inputs = inputs_for(uptrend_candles())
    inputs.option_chain = replace(inputs.option_chain, fetched_at=inputs.now + timedelta(seconds=1))
    snapshot = engine.build_snapshot(inputs)
    assert snapshot.option_chain is None
    assert snapshot.option_metrics.atm_strike is None


def test_unpriced_exit_blocks_further_risk_and_survives_restart(tmp_path):
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    from app.storage.journal import recover
    engine, _, journal = make_engine(tmp_path)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert engine.position is not None
    stop = engine.position.plan.stop
    engine.monitor_price(result.snapshot.timestamp + timedelta(seconds=1), stop - 1, None)
    assert engine.risk.state.valuation_incomplete
    assert any("valuation" in reason for reason in engine.risk._limit_checks(ist(12, 0)))
    state = recover(engine.settings, journal.store)
    assert state.day_state.valuation_incomplete


@pytest.mark.parametrize("field", ["underlying_updated_at", "option_chain_updated_at"])
def test_data_arriving_during_the_cycle_is_not_future(field):
    """2026-10-12: a tick/chain stamped ~1 s after the cycle reference discarded 2 cycles."""
    report = HealthMonitor(Settings()).report(**healthy_args(**{field: ist(11, 35, 2)}))
    assert report.may_signal
    assert "market data timestamp is in the future" not in report.blocking_reasons


@pytest.mark.parametrize("field", ["underlying_updated_at", "option_chain_updated_at"])
def test_genuinely_future_data_still_blocks(field):
    report = HealthMonitor(Settings()).report(**healthy_args(**{field: ist(11, 35, 30)}))
    assert not report.may_signal
    assert "market data timestamp is in the future" in report.blocking_reasons


def test_use_of_the_future_tolerance_is_logged(caplog):
    import logging
    with caplog.at_level(logging.INFO):
        HealthMonitor(Settings()).report(**healthy_args(underlying_updated_at=ist(11, 35, 2)))
    assert any("Data arrived during the cycle: tick 2.00s" in r.getMessage() for r in caplog.records)
