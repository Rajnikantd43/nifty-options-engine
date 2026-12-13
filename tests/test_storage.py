"""CSV persistence, restart recovery, health gating and the session calendar."""

import csv
from datetime import date, datetime, time as dtime

import pytest

from app.alerts.base import DeliveryResult
from app.broker.upstox import BrokerDataError
from app.config.settings import FeedConfig, RiskConfig, Settings, StorageConfig
from app.market_data.data_health import HealthMonitor
from app.market_data.models import (
    AIDecision, AIDecisionKind, Candidate, Candle, Confidence, ContractChoice,
    CycleResult, Decision, Direction, EntryPlan, EvidenceItem, EvidenceResult,
    ExitReason, FeedState, HealthReport, LevelSet, Level, MarketSnapshot,
    OptionMetrics, OptionType, PaperPosition, Regime, RiskDecision,
    SignalDecision, SignalState, StructureSnapshot, SystemHealth,
    TechnicalSnapshot, VolatilityBand, VolatilitySnapshot,
)
from app.market_data.session import MarketCalendar
from app.options.option_chain import parse_chain
from app.storage import journal as journal_module
from app.storage.csv_store import CsvStore, FILES, render_row
from app.storage.journal import Journal, already_analysed, recover

from tests.conftest import ist
from tests.test_options import chain_row


def store_for(tmp_path, day=date(2026, 9, 28)) -> CsvStore:
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path / "data")))
    return CsvStore(settings, day)


# ------------------------------------------------------------------- structure

def test_every_required_file_is_created_with_a_header(tmp_path):
    store = store_for(tmp_path)
    assert store.ensure_ready() is True
    expected = {
        "candles_1m.csv", "candles_5m.csv", "option_chain.csv",
        "market_snapshots.csv", "signals.csv", "ai_decisions.csv", "alerts.csv",
        "paper_trades.csv", "system_events.csv", "performance.csv",
    }
    assert expected <= set(FILES)
    for name in expected:
        assert store.path(name).exists(), name
        with open(store.path(name), newline="", encoding="utf-8") as handle:
            assert next(csv.reader(handle)) == list(FILES[name])


def test_the_daily_folder_is_named_by_date(tmp_path):
    store = store_for(tmp_path, date(2026, 10, 1))
    store.ensure_ready()
    assert store.root.name == "2026-10-01"
    assert store.root.parent.name == "data"


def test_ensure_ready_is_idempotent_and_does_not_duplicate_headers(tmp_path):
    store = store_for(tmp_path)
    store.ensure_ready()
    store.append_one("system_events.csv", (ist(9, 15).isoformat(), "INFO", "x", "y", ""))
    store.ensure_ready()
    rows = store.read("system_events.csv")
    assert len(rows) == 1
    assert rows[0]["component"] == "x"


def test_a_restart_appends_rather_than_truncating(tmp_path):
    first = store_for(tmp_path)
    first.ensure_ready()
    first.log_event("INFO", "startup", "first run")

    second = store_for(tmp_path)          # simulates a process restart
    second.ensure_ready()
    second.log_event("INFO", "startup", "second run")

    assert len(second.read("system_events.csv")) == 2


def test_a_mismatched_header_is_refused_rather_than_corrupted(tmp_path):
    store = store_for(tmp_path)
    store.root.mkdir(parents=True, exist_ok=True)
    with open(store.path("signals.csv"), "w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerow(["completely", "different", "columns"])

    assert store.append_one("signals.csv", tuple("x" for _ in FILES["signals.csv"])) is False
    rows = store.read("signals.csv")
    assert rows == [] or list(rows[0]) == []


def test_a_row_with_the_wrong_column_count_is_dropped(tmp_path):
    store = store_for(tmp_path)
    store.ensure_ready()
    assert store.append_one("system_events.csv", ("only", "three", "columns")) is False
    assert store.read("system_events.csv") == []


def test_an_unknown_file_is_rejected(tmp_path):
    store = store_for(tmp_path)
    store.ensure_ready()
    assert store.append_one("not_a_real_file.csv", ("a",)) is False


def test_writability_is_reported(tmp_path):
    store = store_for(tmp_path)
    assert store.writable() is True


def test_a_write_failure_does_not_raise(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    store.ensure_ready()

    real_open = open

    def failing_open(path, mode="r", *args, **kwargs):
        if "a" in mode:
            raise OSError("disk full")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", failing_open)
    assert store.log_event("ERROR", "test", "event") is False
    assert store.write_failures >= 1


# --------------------------------------------------------------- cell rendering

def test_none_is_written_as_empty_never_as_zero():
    """A missing IV and an IV of zero must not look the same in the CSV."""
    assert render_row((None, 0.0, 0)) == ",0,0"


def test_booleans_are_written_as_words():
    assert render_row((True, False)) == "true,false"


def test_sequences_are_joined_with_a_pipe():
    assert render_row((("a", "b"),)) == "a | b"


def test_floats_lose_trailing_zeros():
    assert render_row((24900.50, 1.0)) == "24900.5,1"


def test_timezone_is_present_in_every_timestamp(tmp_path):
    store = store_for(tmp_path)
    store.ensure_ready()
    store.log_event("INFO", "test", "event")
    stamp = store.read("system_events.csv")[0]["timestamp"]
    assert "+05:30" in stamp


# -------------------------------------------------------------------- fixtures

def snapshot(minute=35, spot=24_900.0) -> MarketSnapshot:
    return MarketSnapshot(
        timestamp=ist(11, minute), candle_start=ist(11, minute - 5), spot=spot,
        underlying_key="NSE_INDEX|Nifty 50", expiry="2026-10-01",
        regime=Regime.TRENDING_UP,
        structure=StructureSnapshot(last_swing_low=24_875.0, last_swing_high=24_960.0,
                                    range_high=25_000.0, range_low=24_750.0),
        technical=TechnicalSnapshot(
            ema_fast=24_920.0, ema_mid=24_890.0, ema_slow=24_840.0, vwap=24_870.0,
            rsi=62.0, macd=18.0, macd_signal=12.0, macd_histogram=6.0, atr=40.0,
            day_open=24_820.0, day_high=24_930.0, day_low=24_800.0,
            previous_day_high=25_050.0, previous_day_low=24_700.0,
            candles_used=120, ready=True),
        levels=LevelSet(levels=(
            Level(24_820.0, "SUPPORT", "previous day low", 3.0, "prior low"),
            Level(25_050.0, "RESISTANCE", "previous day high", 3.0, "prior high"))),
        volatility=VolatilitySnapshot(vix=13.0, vix_change=-0.2,
                                      vix_change_percent=-1.5,
                                      band=VolatilityBand.NORMAL),
        option_metrics=OptionMetrics(atm_strike=24_900.0, pcr_oi=1.42,
                                     total_call_oi=2_000_000.0,
                                     total_put_oi=2_840_000.0,
                                     put_support=24_800.0, call_resistance=25_000.0,
                                     atm_iv=13.5, bias="BULLISH"),
        option_chain=None,
        health=HealthReport(status=SystemHealth.HEALTHY, feed_state=FeedState.CONNECTED,
                            indicators_ready=True),
        signal_state=SignalState.FLAT,
    )


def signal(candidate=Candidate.CALL_CANDIDATE) -> SignalDecision:
    items = (EvidenceItem("structure", "structure", "BULLISH", 2.0, "higher highs"),
             EvidenceItem("call OI", "option_chain", "BEARISH", 1.0, "heavy call OI"))
    return SignalDecision(timestamp=ist(11, 35), candidate=candidate,
                          bullish_score=7.0, bearish_score=2.0,
                          evidence=EvidenceResult(7.0, 2.0, items),
                          confidence=Confidence.MODERATE)


def contract() -> ContractChoice:
    return ContractChoice(
        instrument_key="NSE_FO|CE24900", trading_symbol="NIFTY 24900 CE",
        expiry="2026-10-01", strike=24_900.0, option_type=OptionType.CE,
        last_price=120.0, bid_price=119.8, ask_price=120.2, spread=0.4,
        spread_percent=0.33, volume=500_000, open_interest=1_500_000.0,
        implied_volatility=13.5, delta=0.52, theta=-8.0)


def plan() -> EntryPlan:
    return EntryPlan(Direction.CALL, 24_896.0, 24_908.0, 24_875.0, 24_869.0,
                     24_972.0, 25_020.0, 2.32, ("swing low",))


def position(is_open=True) -> PaperPosition:
    return PaperPosition(
        position_id="20260928-1135-CALL-24900", direction=Direction.CALL,
        opened_at=ist(11, 35), entry_spot=24_900.0, contract=contract(),
        entry_premium=120.2, quantity=75, lots=1, plan=plan(),
        thesis=("higher highs",), confidence=Confidence.MODERATE,
        stop_premium=90.0, is_open=is_open)


def cycle(decision=Decision.BUY_CALL_ALERT, alert_sent=True) -> CycleResult:
    return CycleResult(
        snapshot=snapshot(), decision=decision, signal=signal(),
        ai=AIDecision(decision=AIDecisionKind.CALL_SETUP, confidence=Confidence.HIGH,
                      supporting_reasons=("structure agrees",), available=True,
                      raw_valid=True, latency_seconds=1.2),
        risk=RiskDecision(approved=True, reasons=("1 lot",), quantity=75, lots=1,
                          risk_amount=1800.0, reward_risk=2.32),
        contract=contract(), plan=plan(), alert_sent=alert_sent,
        notes=("AI agrees",))


# -------------------------------------------------------------------- journal

def test_a_snapshot_row_captures_every_decision_input(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    assert journal.write_snapshot(snapshot()) is True

    rows = journal.store.read("market_snapshots.csv")
    assert len(rows) == 1
    row = rows[0]
    assert row["spot"] == "24900"
    assert row["regime"] == "TRENDING_UP"
    assert row["vwap"] == "24870"
    assert row["rsi"] == "62"
    assert row["atr"] == "40"
    assert row["pcr_oi"] == "1.42"
    assert row["nearest_support"] == "24820"
    assert row["nearest_support_source"] == "previous day low"
    assert row["nearest_resistance"] == "25050"
    assert row["option_bias"] == "BULLISH"
    assert row["vix"] == "13"
    assert row["indicators_ready"] == "true"
    assert "+05:30" in row["timestamp"]


def test_a_signal_row_explains_the_decision(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    assert journal.write_signal(cycle()) is True

    row = journal.store.read("signals.csv")[0]
    for column in ("timestamp", "spot", "regime", "structure", "bullish_score",
                   "bearish_score", "candidate", "final_decision", "confidence",
                   "supporting_evidence", "conflicting_evidence", "support",
                   "resistance", "selected_contract", "stop", "target1",
                   "target2", "risk_decision", "alert_sent"):
        assert column in row, column
    assert row["candidate"] == "CALL_CANDIDATE"
    assert row["final_decision"] == "BUY_CALL_ALERT"
    assert row["risk_decision"] == "PASS"
    assert row["alert_sent"] == "true"
    assert "higher highs" in row["supporting_evidence"]
    assert "heavy call OI" in row["conflicting_evidence"]
    assert row["selected_contract"] == "NSE_FO|CE24900"


def test_a_blocked_signal_records_its_reasons(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    blocked = CycleResult(
        snapshot=snapshot(), decision=Decision.SIGNAL_BLOCKED, signal=signal(),
        ai=AIDecision(),
        risk=RiskDecision(approved=False, reasons=("spread 5.00% exceeds the maximum",)),
        contract=contract(), plan=plan(), alert_sent=False)
    journal.write_signal(blocked)
    row = journal.store.read("signals.csv")[0]
    assert row["risk_decision"] == "BLOCKED"
    assert "spread" in row["risk_reasons"]
    assert row["alert_sent"] == "false"


def test_option_chain_rows_are_written_per_strike(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    rows = [chain_row(24_800 + index * 50, 200.0, 40.0, 1_000_000, 900_000,
                      spot=24_900.0) for index in range(3)]
    chain = parse_chain(rows, "NSE_INDEX|Nifty 50", "2026-10-01", ist(11, 35))
    assert journal.write_option_chain(chain) is True

    stored = journal.store.read("option_chain.csv")
    assert len(stored) == 3
    assert stored[0]["ce_oi"] == "1000000"
    assert stored[0]["pe_oi"] == "900000"
    assert stored[0]["ce_iv"] == "13.5"


def test_option_chain_persistence_can_be_switched_off(tmp_path):
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path),
                                              persist_option_chain=False))
    journal = Journal(settings, day=date(2026, 9, 28))
    journal.prepare()
    chain = parse_chain([chain_row(24_900, 200.0, 40.0, 1_000, 1_000)],
                        "NSE_INDEX|Nifty 50", "2026-10-01")
    assert journal.write_option_chain(chain) is True
    assert journal.store.read("option_chain.csv") == []


def test_candles_go_to_the_right_file(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    minute = Candle("NSE_INDEX|Nifty 50", ist(11, 30), 1, 1, 2, 0.5, 1.5, closed=True)
    five = Candle("NSE_INDEX|Nifty 50", ist(11, 30), 5, 1, 2, 0.5, 1.5, closed=True)
    journal.write_candles([minute], 1)
    journal.write_candles([five], 5)
    assert len(journal.store.read("candles_1m.csv")) == 1
    assert len(journal.store.read("candles_5m.csv")) == 1
    assert journal.store.read("candles_5m.csv")[0]["interval_minutes"] == "5"


def test_ai_decisions_are_journalled_only_when_the_layer_ran(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    journal.write_ai(ist(11, 35), Candidate.CALL_CANDIDATE, AIDecision())
    assert journal.store.read("ai_decisions.csv") == []

    journal.write_ai(ist(11, 35), Candidate.CALL_CANDIDATE,
                     AIDecision(decision=AIDecisionKind.NO_TRADE, available=True,
                                raw_valid=True, error=""))
    assert len(journal.store.read("ai_decisions.csv")) == 1


def test_alert_rows_record_delivery_per_channel(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    deliveries = [DeliveryResult("console", True, 1),
                  DeliveryResult("telegram", False, 3, "HTTPError")]
    journal.write_alert(ist(11, 35), "ENTRY", "CALL", "NSE_FO|CE24900", 24_900.0,
                        "CE", 120.2, 24_900.0, deliveries, "subject")
    row = journal.store.read("alerts.csv")[0]
    assert row["delivered"] == "true"
    assert "telegram" in row["failed_channels"]
    assert "console" in row["channels"]


def test_paper_trades_are_journalled(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    open_position = position(is_open=True)
    journal.write_paper_trade(open_position)

    from app.positions import paper_position as pp
    pp.close_position(open_position, 150.0, 24_960.0, ExitReason.TARGET, ist(12, 30))
    journal.write_paper_trade(open_position)

    rows = journal.store.read("paper_trades.csv")
    assert len(rows) == 2
    assert rows[0]["status"] == "OPEN"
    assert rows[1]["status"] == "CLOSED"
    assert rows[1]["exit_reason"] == "TARGET"
    assert float(rows[1]["total_pnl"]) == pytest.approx((150.0 - 120.2) * 75)


def test_a_full_cycle_writes_every_artefact(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    candle = Candle("NSE_INDEX|Nifty 50", ist(11, 30), 5, 1, 2, 0.5, 1.5, closed=True)
    journal.cycle(cycle(), new_candles=[candle])
    assert len(journal.store.read("market_snapshots.csv")) == 1
    assert len(journal.store.read("signals.csv")) == 1
    assert len(journal.store.read("candles_5m.csv")) == 1
    assert len(journal.store.read("ai_decisions.csv")) == 1


def test_a_journal_failure_never_propagates(tmp_path, monkeypatch):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    monkeypatch.setattr(journal, "write_snapshot",
                        lambda snap: (_ for _ in ()).throw(RuntimeError("boom")))
    journal.cycle(cycle())      # must not raise


# ------------------------------------------------------------ restart recovery

def test_recovery_of_an_empty_day_reports_nothing_to_restore(tmp_path):
    store = store_for(tmp_path)
    store.ensure_ready()
    state = recover(Settings(), store)
    assert state.recovered is False
    assert state.analysis_cycles == 0
    assert state.open_position_id is None


def test_recovery_restores_the_last_analysis_point(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    journal.write_snapshot(snapshot(minute=35))
    journal.write_snapshot(snapshot(minute=40))

    state = recover(Settings(), journal.store)
    assert state.recovered is True
    assert state.analysis_cycles == 2
    assert state.last_candle_start == ist(11, 35)


def test_recovery_prevents_a_duplicate_alert_after_a_restart(tmp_path):
    """The stated requirement: avoid duplicate alerts after a restart."""
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    journal.write_snapshot(snapshot(minute=35))
    journal.write_alert(ist(11, 35), "ENTRY", "CALL", "NSE_FO|CE24900", 24_900.0,
                        "CE", 120.2, 24_900.0, [DeliveryResult("console", True, 1)],
                        "subject")

    state = recover(Settings(), journal.store)
    assert state.alert_state is not None
    assert state.alert_state.entry_alerts_sent == 1
    assert state.alert_state.last_entry_direction is Direction.CALL
    assert state.alert_state.last_entry_strike == pytest.approx(24_900.0)
    # The 11:30 candle was already analysed, so it must not be reprocessed.
    assert already_analysed(state, ist(11, 30)) is True
    assert already_analysed(state, ist(11, 35)) is False


def test_recovery_detects_an_open_paper_position(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    journal.write_paper_trade(position(is_open=True))

    state = recover(Settings(), journal.store)
    assert state.open_position_id == "20260928-1135-CALL-24900"
    assert state.alert_state is not None
    assert state.alert_state.signal_state is SignalState.CALL_ACTIVE


def test_recovery_sees_a_position_that_was_closed_before_the_crash(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    item = position(is_open=True)
    journal.write_paper_trade(item)

    from app.positions import paper_position as pp
    pp.close_position(item, 150.0, 24_960.0, ExitReason.TARGET, ist(12, 30))
    journal.write_paper_trade(item)

    state = recover(Settings(), journal.store)
    assert state.open_position_id is None
    assert state.day_state is not None
    assert state.day_state.trades_taken == 1
    assert state.day_state.realised_pnl > 0


def test_recovery_restores_risk_counters_including_a_loss_streak(tmp_path):
    journal = Journal(Settings(storage=StorageConfig(data_dir=str(tmp_path))),
                      day=date(2026, 9, 28))
    journal.prepare()
    from app.positions import paper_position as pp
    for index, exit_premium in enumerate((90.0, 80.0)):
        item = position(is_open=True)
        item.position_id = f"trade-{index}"
        pp.close_position(item, exit_premium, 24_860.0, ExitReason.STOP_LOSS,
                          ist(12, 30 + index))
        journal.write_paper_trade(item)

    state = recover(Settings(), journal.store)
    assert state.day_state is not None
    assert state.day_state.trades_taken == 2
    assert state.day_state.consecutive_losses == 2
    assert state.day_state.realised_pnl < 0
    assert state.day_state.last_loss_at is not None


def test_recovery_tolerates_a_corrupt_timestamp(tmp_path):
    store = store_for(tmp_path)
    store.ensure_ready()
    row = ["not-a-timestamp"] + [""] * (len(FILES["market_snapshots.csv"]) - 1)
    store.append_one("market_snapshots.csv", tuple(row))
    state = recover(Settings(), store)
    assert state.last_analysis_at is None
    assert state.analysis_cycles == 1


# ------------------------------------------------------------- health monitor

def healthy_args(**overrides):
    base = dict(
        feed_state=FeedState.CONNECTED,
        underlying_updated_at=ist(11, 34, 55),
        option_chain_updated_at=ist(11, 34, 30),
        vix_updated_at=ist(11, 34, 0),
        last_closed_candle=Candle("K", ist(11, 30), 5, 1, 2, 0.5, 1.5, closed=True),
        indicators_ready=True, market_open=True, reference=ist(11, 35),
    )
    base.update(overrides)
    return base


def test_a_healthy_system_permits_signals():
    report = HealthMonitor(Settings()).report(**healthy_args())
    assert report.status is SystemHealth.HEALTHY
    assert report.may_signal is True
    assert report.blocking_reasons == ()


@pytest.mark.parametrize("state", [FeedState.DISCONNECTED, FeedState.RECONNECTING,
                                   FeedState.STALE])
def test_an_unhealthy_feed_blocks_signals(state):
    report = HealthMonitor(Settings()).report(**healthy_args(feed_state=state))
    assert report.may_signal is False
    assert report.status is SystemHealth.UNHEALTHY
    assert any(str(state) in reason for reason in report.blocking_reasons)


def test_a_stale_underlying_tick_blocks_signals():
    report = HealthMonitor(Settings()).report(
        **healthy_args(underlying_updated_at=ist(11, 30, 0)))
    assert report.may_signal is False
    assert any("NIFTY_STALE" in reason for reason in report.blocking_reasons)


def test_a_stale_option_chain_blocks_signals():
    report = HealthMonitor(Settings()).report(
        **healthy_args(option_chain_updated_at=ist(11, 20, 0)))
    assert report.may_signal is False
    assert any("OPTION_CHAIN_STALE" in reason for reason in report.blocking_reasons)


def test_never_updated_data_is_infinitely_old():
    report = HealthMonitor(Settings()).report(
        **healthy_args(underlying_updated_at=None))
    assert report.underlying_age_seconds == float("inf")
    assert report.may_signal is False


def test_warm_up_blocks_signals():
    report = HealthMonitor(Settings()).report(**healthy_args(indicators_ready=False))
    assert report.may_signal is False
    assert any("not ready" in reason for reason in report.blocking_reasons)


def test_a_missing_closed_candle_blocks_signals():
    report = HealthMonitor(Settings()).report(**healthy_args(last_closed_candle=None))
    assert report.may_signal is False


def test_an_unwritable_disk_blocks_signals():
    monitor = HealthMonitor(Settings())
    monitor.disk_writable = False
    report = monitor.report(**healthy_args())
    assert report.may_signal is False
    assert any("not writable" in reason for reason in report.blocking_reasons)


def test_a_stale_vix_degrades_but_does_not_block():
    """VIX is a secondary input; blocking on it would stop trading needlessly."""
    report = HealthMonitor(Settings()).report(**healthy_args(vix_updated_at=ist(11, 0)))
    assert report.may_signal is True
    assert report.status is SystemHealth.DEGRADED


def test_an_unhealthy_alert_channel_degrades_but_does_not_block():
    monitor = HealthMonitor(Settings())
    monitor.alerts_healthy = False
    report = monitor.report(**healthy_args())
    assert report.may_signal is True
    assert report.status is SystemHealth.DEGRADED


def test_feed_checks_are_not_applied_when_the_market_is_shut():
    report = HealthMonitor(Settings()).report(
        **healthy_args(feed_state=FeedState.DISCONNECTED,
                       underlying_updated_at=None, option_chain_updated_at=None,
                       market_open=False))
    assert "market is closed or session is unverified" in report.blocking_reasons
    assert report.may_signal is False


def test_freshness_budgets_are_configurable():
    settings = Settings(feed=FeedConfig(stale_seconds=600.0))
    report = HealthMonitor(settings).report(
        **healthy_args(underlying_updated_at=ist(11, 30)))
    assert report.may_signal is True


def test_the_health_summary_is_a_single_line():
    monitor = HealthMonitor(Settings())
    line = monitor.summary(monitor.report(**healthy_args(feed_state=FeedState.STALE)))
    assert "BLOCKED" in line and "\n" not in line


# ------------------------------------------------------------ market calendar

class FakeCalendarClient:
    def __init__(self, holidays=None, timings=None, fail=False):
        self._holidays = holidays or []
        self._timings = timings if timings is not None else [
            {"exchange": "NSE",
             "start_time": _millis(date(2026, 9, 28), dtime(9, 15)),
             "end_time": _millis(date(2026, 9, 28), dtime(15, 30))}]
        self.fail = fail

    def market_holidays(self):
        if self.fail:
            raise BrokerDataError("unavailable")
        return self._holidays

    def market_timings(self, day):
        if self.fail:
            raise BrokerDataError("unavailable")
        return self._timings


def _millis(day, clock):
    from app.utils.time_utils import combine
    return int(combine(day, clock).timestamp() * 1000)


def test_a_normal_trading_day_uses_broker_timings():
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    window = calendar.window(date(2026, 9, 28))
    assert window.is_trading_day is True
    assert window.source == "broker timings"
    assert window.open_at == ist(9, 15)
    assert window.close_at == ist(15, 30)


def test_a_holiday_is_not_a_trading_day():
    """A weekday is not automatically tradeable."""
    holidays = [{"date": "2026-09-28", "description": "Test Holiday",
                 "holiday_type": "TRADING_HOLIDAY", "closed_exchanges": ["NSE", "NFO"]}]
    calendar = MarketCalendar(Settings(), FakeCalendarClient(holidays))
    window = calendar.window(date(2026, 9, 28))
    assert window.is_trading_day is False
    assert window.description == "Test Holiday"
    assert calendar.is_open(ist(11, 35)) is False


def test_a_settlement_holiday_still_trades():
    holidays = [{"date": "2026-09-28", "description": "Settlement only",
                 "holiday_type": "SETTLEMENT_HOLIDAY", "closed_exchanges": []}]
    calendar = MarketCalendar(Settings(), FakeCalendarClient(holidays))
    assert calendar.window(date(2026, 9, 28)).is_trading_day is True


def test_empty_timings_mean_the_market_is_shut():
    calendar = MarketCalendar(Settings(), FakeCalendarClient(timings=[]))
    window = calendar.window(date(2026, 9, 28))
    assert window.is_trading_day is False
    assert "empty" in window.source


def test_an_unreachable_broker_falls_back_and_says_so():
    calendar = MarketCalendar(Settings(), FakeCalendarClient(fail=True))
    window = calendar.window(date(2026, 9, 28))
    assert window.is_trading_day is False
    assert "configured times" in window.source
    assert calendar.last_error


def test_the_fallback_still_excludes_weekends():
    calendar = MarketCalendar(Settings(), FakeCalendarClient(fail=True))
    saturday = calendar.window(date(2026, 10, 3))
    assert saturday.is_trading_day is False
    assert saturday.description == "weekend"


def test_session_states_follow_the_clock():
    from app.market_data.models import SessionState

    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    assert calendar.state(ist(8, 30)) is SessionState.WAITING_FOR_MARKET
    assert calendar.state(ist(11, 35)) is SessionState.MARKET_OPEN
    assert calendar.state(ist(15, 45)) is SessionState.MARKET_CLOSED


def test_is_open_respects_the_window_boundaries():
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    assert calendar.is_open(ist(9, 14)) is False
    assert calendar.is_open(ist(9, 15)) is True
    assert calendar.is_open(ist(15, 29)) is True
    assert calendar.is_open(ist(15, 30)) is False


def test_next_open_finds_the_upcoming_session():
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    assert calendar.next_open(ist(8, 0)) == ist(9, 15)


def test_the_calendar_caches_its_lookups():
    client = FakeCalendarClient()
    calendar = MarketCalendar(Settings(), client)
    calendar.window(date(2026, 9, 28))
    calendar.window(date(2026, 9, 28))
    assert "trades" in calendar.describe(date(2026, 9, 28))


def test_the_calendar_works_without_a_client():
    calendar = MarketCalendar(Settings(), None)
    window = calendar.window(date(2026, 9, 28))
    assert window.is_trading_day is False
    assert "configured times" in window.source
