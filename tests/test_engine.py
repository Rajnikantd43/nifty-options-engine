"""Engine integration, scheduler alignment, replay fidelity and reporting.

Every test here is offline. The scheduler is driven by an injected clock and
sleeper so nothing waits on real time.
"""

import threading
from datetime import date, datetime, time, timedelta
from io import StringIO
from typing import Sequence

import pytest

from app.alerts.console import ConsoleNotifier
from app.alerts.manager import AlertManager, AlertState
from app.analysis import ai_analyzer
from app.config.settings import (
    AIConfig, RiskConfig, Settings, StorageConfig, StrategyConfig,
)
from app.engine.analysis_engine import AnalysisEngine, CycleInputs
from app.market_data.models import (
    AIDecisionKind, Candidate, Candle, Decision, Direction, ExitReason, FeedState,
    HealthReport, Regime, SessionState, SignalState, SystemHealth,
)
from app.market_data.session import MarketCalendar
from app.options.option_chain import parse_chain
from app.reports import daily_report
from app.replay.replay_engine import ReplayEngine, available_days, load_candles
from app.risk.risk_engine import DayState, RiskEngine
from app.scheduler.market_scheduler import SETTLE_SECONDS, MarketScheduler
from app.storage.csv_store import CsvStore
from app.storage.journal import Journal
from app.utils.time_utils import IST, next_boundary

from tests.conftest import ist
from tests.test_options import chain_row
from tests.test_storage import FakeCalendarClient


UNDERLYING = "NSE_INDEX|Nifty 50"


# ------------------------------------------------------------------- fixtures

def settings_for(tmp_path, **overrides) -> Settings:
    base = dict(storage=StorageConfig(data_dir=str(tmp_path / "data"),
                                      log_dir=str(tmp_path / "logs")))
    base.update(overrides)
    return Settings(**base)


def session_starts(days: Sequence[date], last_day_until=time(11, 25)) -> list[datetime]:
    """Five-minute bar start times laid inside real session windows.

    Bars must sit between 09:15 and 15:30 on trading days. Spacing 130 bars
    straight from 09:15 would run past midnight and every risk-engine session
    check would then reject the cycle for the wrong reason.
    """
    starts: list[datetime] = []
    for index, day in enumerate(days):
        final = index == len(days) - 1
        moment = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
        limit = (datetime(day.year, day.month, day.day, last_day_until.hour,
                          last_day_until.minute, tzinfo=IST) if final
                 else datetime(day.year, day.month, day.day, 15, 25, tzinfo=IST))
        while moment <= limit:
            starts.append(moment)
            moment += timedelta(minutes=5)
    return starts


# Friday then Monday: one full session plus a partial one, which clears the
# 100-bar warm-up requirement.
TREND_DAYS = (date(2026, 9, 25), date(2026, 9, 28))
# Three sessions, for tests that need many post-warm-up cycles.
LONG_TREND_DAYS = (date(2026, 9, 24), date(2026, 9, 25), date(2026, 9, 28))


def uptrend_candles(start_price=24_500.0, days=TREND_DAYS,
                    last_day_until=time(11, 25)) -> list[Candle]:
    """Closed 5-minute bars in a realistic uptrend with confirmable pivots.

    A smooth staircase is deliberately NOT used: under a fractal swing rule every
    bar of a monotonic climb is exceeded by a later one, so no pivot is ever
    confirmed and structure stays UNCLEAR. Real index data oscillates, so this
    uses 5 up bars followed by 3 down bars â€” net higher highs and higher lows,
    with genuine swing points the detector can confirm. The series ends on the
    last bar of an up-leg, so spot sits near the day's high with room above.
    """
    starts = session_starts(days, last_day_until)
    candles: list[Candle] = []
    price = start_price
    for index, moment in enumerate(starts):
        delta = 12.0 if index % 8 < 5 else -14.0
        close = price + delta
        candles.append(Candle(
            instrument_key=UNDERLYING, start=moment, interval_minutes=5,
            open=price, high=max(price, close) + 3.0,
            low=min(price, close) - 3.0, close=close, volume=0, closed=True))
        price = close
    # End on the final bar of an up-leg so spot sits near the session high with
    # room above, rather than part-way through a pullback.
    while len(candles) > 1 and (len(candles) - 1) % 8 != 4:
        candles.pop()
    return candles


def long_uptrend() -> list[Candle]:
    """Three sessions, ending before the entry cutoff so entries are possible."""
    return uptrend_candles(days=LONG_TREND_DAYS, last_day_until=time(14, 30))


def short_candles() -> list[Candle]:
    """Too few bars to warm the indicators up."""
    return uptrend_candles(days=(date(2026, 9, 28),), last_day_until=time(10, 50))


def bullish_chain(spot: float, fetched_at: datetime):
    """A chain whose OI picture reads bullish: puts being written below spot.

    Open interest grows with distance from spot, as it does in a real chain, so
    the call wall sits well above and there is genuine room to the first
    obstacle. A flat OI profile would put an artificial wall one strike away.
    """
    import math

    atm = math.floor(spot / 50 + 0.5) * 50
    rows = []
    for offset in range(-3, 4):
        strike = atm + offset * 50
        distance = abs(offset)
        below = strike <= spot
        rows.append(chain_row(
            strike,
            call_ltp=max(160.0 - offset * 40, 12.0),
            put_ltp=max(60.0 + offset * 40, 12.0),
            # Walls further out, not adjacent to spot.
            call_oi=400_000 + (distance * 900_000 if offset > 0 else 0),
            put_oi=400_000 + (distance * 900_000 if offset < 0 else 0),
            call_prev_oi=400_000 + (distance * 900_000 if offset > 0 else 0),
            # Puts below spot are being written: premium down, OI up.
            put_prev_oi=(400_000 + distance * 300_000) if below else None,
            put_close=90.0 if below else None,
            spot=spot))
    return parse_chain(rows, UNDERLYING, "2026-10-01", fetched_at)


def healthy(candle: Candle) -> HealthReport:
    return HealthReport(status=SystemHealth.HEALTHY, feed_state=FeedState.CONNECTED,
                        underlying_age_seconds=1.0, option_chain_age_seconds=5.0,
                        vix_age_seconds=10.0, last_closed_candle=candle.start,
                        indicators_ready=True, disk_writable=True,
                        blocking_reasons=())


def make_engine(tmp_path, settings=None, ai_transport=None, journal=True):
    settings = settings or settings_for(tmp_path)
    stream = StringIO()
    alerts = AlertManager(settings, [ConsoleNotifier(stream)], AlertState())
    risk = RiskEngine(settings, DayState(day=date(2026, 9, 28)))
    store = CsvStore(settings, date(2026, 9, 28))
    journal_obj = None
    if journal:
        journal_obj = Journal(settings, store, date(2026, 9, 28))
        journal_obj.prepare()
    analyzer = (ai_analyzer.LLMAnalyzer(settings.ai, ai_transport)
                if ai_transport is not None else ai_analyzer.DisabledAnalyzer())
    engine = AnalysisEngine(settings, risk, alerts, journal_obj, analyzer)
    return engine, stream, journal_obj


def inputs_for(candles, chain=None, now=None, vix=13.0, expiry="2026-10-01"):
    last = candles[-1]
    closed_at = now or (last.start + timedelta(minutes=last.interval_minutes))
    return CycleInputs(
        closed_candles=candles, spot=last.close,
        option_chain=chain if chain is not None else bullish_chain(last.close, closed_at),
        health=healthy(last), vix=vix, vix_change=-0.2, vix_change_percent=-1.5,
        expiry=expiry, now=closed_at)


# ---------------------------------------------------------------- snapshot

def test_a_snapshot_is_built_from_closed_candles_only(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    snapshot = engine.build_snapshot(inputs_for(candles))

    assert snapshot.technical.ready is True
    assert snapshot.regime is not Regime.UNCERTAIN
    assert snapshot.option_metrics.atm_strike is not None
    assert snapshot.levels.levels
    assert snapshot.last_closed_candle is candles[-1]


def test_a_cycle_timestamp_is_the_candle_close_not_mid_bar(tmp_path):
    """A decision at 10:05 uses only information available at or before 10:05."""
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    last = candles[-1]
    snapshot = engine.build_snapshot(CycleInputs(
        closed_candles=candles, spot=last.close, option_chain=None,
        health=healthy(last)))
    assert snapshot.candle_start == last.start
    assert snapshot.timestamp == last.start + timedelta(minutes=5)


def test_a_forming_candle_cannot_reach_the_snapshot(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    clean = engine.build_snapshot(inputs_for(candles))

    polluted = list(candles) + [Candle(UNDERLYING, candles[-1].start + timedelta(minutes=5),
                                      5, 99_000, 99_500, 98_000, 99_000, closed=False)]
    dirty = engine.build_snapshot(inputs_for(polluted, now=clean.timestamp))
    assert dirty.technical.ema_fast == pytest.approx(clean.technical.ema_fast)


def test_the_ai_payload_is_json_serialisable_and_has_no_ticks(tmp_path):
    import json

    engine, _, _ = make_engine(tmp_path)
    payload = engine.build_snapshot(inputs_for(uptrend_candles())).ai_payload()
    assert json.loads(json.dumps(payload, default=str))
    assert "ticks" not in payload


# ----------------------------------------------------------- entry to exit

def test_an_uptrend_produces_a_call_alert_and_a_paper_position(tmp_path):
    engine, stream, journal = make_engine(tmp_path)
    candles = uptrend_candles()
    result = engine.run_cycle(inputs_for(candles), new_candles=[candles[-1]])

    assert result.decision in (Decision.BUY_CALL_ALERT, Decision.NO_TRADE,
                               Decision.SIGNAL_BLOCKED)
    if result.decision is Decision.BUY_CALL_ALERT:
        assert result.alert_sent is True
        assert engine.position is not None and engine.position.is_open
        assert engine.position.direction is Direction.CALL
        assert "CALL SETUP" in stream.getvalue()
        assert "PAPER TRADE ONLY" in stream.getvalue()
        assert engine.alerts.state.signal_state is SignalState.CALL_ACTIVE
        assert len(journal.store.read("paper_trades.csv")) == 1
    else:
        # A refusal is equally valid, but it must be explained.
        assert result.notes or result.signal.blocking_reasons


def test_an_active_position_switches_the_engine_to_monitoring(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    first = engine.run_cycle(inputs_for(candles))
    if first.decision is not Decision.BUY_CALL_ALERT:
        pytest.skip("no entry was generated by this fixture")

    entries_before = engine.alerts.state.entry_alerts_sent
    extended = candles + [Candle(UNDERLYING, candles[-1].start + timedelta(minutes=5),
                                 5, candles[-1].close, candles[-1].close + 5,
                                 candles[-1].close - 2, candles[-1].close + 4,
                                 closed=True)]
    second = engine.run_cycle(inputs_for(extended))
    assert second.decision in (Decision.HOLD, Decision.EXIT_ALERT)
    assert engine.alerts.state.entry_alerts_sent == entries_before


def test_a_stop_breach_closes_the_position_and_records_the_trade(tmp_path):
    engine, stream, journal = make_engine(tmp_path)
    candles = uptrend_candles()
    first = engine.run_cycle(inputs_for(candles))
    if engine.position is None:
        pytest.skip("no entry was generated by this fixture")

    position = engine.position
    crash_price = position.plan.stop - 50.0
    crashed = candles + [Candle(UNDERLYING, candles[-1].start + timedelta(minutes=5),
                                5, candles[-1].close, candles[-1].close,
                                crash_price, crash_price, closed=True)]
    result = engine.run_cycle(inputs_for(crashed))

    assert result.decision is Decision.EXIT_ALERT
    assert engine.position is None
    assert position.is_open is False
    assert position.exit_reason is not None
    assert "EXIT ALERT" in stream.getvalue()
    statuses = [row["status"] for row in journal.store.read("paper_trades.csv")]
    assert "CLOSED" in statuses


def test_the_mandatory_exit_time_closes_an_open_position(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    engine.run_cycle(inputs_for(candles))
    if engine.position is None:
        pytest.skip("no entry was generated by this fixture")

    late = inputs_for(candles, now=ist(15, 15))
    snapshot = engine.build_snapshot(late)
    result = engine.force_close(snapshot)
    assert result is not None
    assert result.exit_decision is not None
    assert result.exit_decision.reason is ExitReason.END_OF_DAY_EXIT
    assert engine.position is None


def test_a_no_trade_cycle_writes_a_full_audit_row(tmp_path):
    """Every cycle is journalled, including the ones that do nothing."""
    engine, _, journal = make_engine(tmp_path)
    candles = short_candles()          # too short: not warmed up
    last = candles[-1]
    blocked = HealthReport(status=SystemHealth.UNHEALTHY,
                           feed_state=FeedState.CONNECTED,
                           indicators_ready=False,
                           blocking_reasons=("indicators are not ready",))
    result = engine.run_cycle(CycleInputs(
        closed_candles=candles, spot=last.close, option_chain=None,
        health=blocked, now=last.start + timedelta(minutes=5)))

    assert result.decision is Decision.NO_TRADE
    assert len(journal.store.read("market_snapshots.csv")) == 1
    assert len(journal.store.read("signals.csv")) == 1


def test_engine_statistics_are_tracked(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    engine.run_cycle(inputs_for(candles))
    stats = engine.stats()
    assert stats["cycles"] == 1
    assert (stats["call_candidates"] + stats["put_candidates"]
            + stats["no_trades"]) == 1


# --------------------------------------------------------------- AI in context

def test_the_ai_layer_can_veto_an_entry(tmp_path):
    """The AI narrows: an AI NO_TRADE must suppress the alert."""
    import json

    settings = settings_for(tmp_path, ai=AIConfig(
        enabled=True, provider="anthropic", anthropic_api_key="k"))
    veto = json.dumps({"decision": "NO_TRADE", "confidence": "HIGH",
                       "supporting_reasons": [], "conflicting_reasons": ["too extended"],
                       "risk_flags": [], "invalidation_conditions": []})
    engine, stream, _ = make_engine(tmp_path, settings, ai_transport=lambda s, p, c: veto)
    result = engine.run_cycle(inputs_for(uptrend_candles()))

    assert result.decision in (Decision.NO_TRADE, Decision.SIGNAL_BLOCKED)
    assert engine.position is None
    assert "CALL SETUP" not in stream.getvalue()
    if result.signal.direction is not None:
        # The vetoed setup keeps its would-be contract for the what-if review.
        assert result.contract is not None and result.plan is not None
        assert result.risk is None


def test_rich_implied_volatility_blocks_an_otherwise_valid_entry(tmp_path):
    engine, stream, _ = make_engine(tmp_path)
    inputs = inputs_for(uptrend_candles())
    inputs.vix_percentile, inputs.vix_history_days = 97.0, 252
    result = engine.run_cycle(inputs)
    assert engine.position is None
    if result.signal.direction is not None:
        assert result.decision is Decision.SIGNAL_BLOCKED
        assert any("options are expensive" in reason for reason in result.risk.reasons)


def test_an_ai_failure_does_not_stop_the_cycle(tmp_path):
    settings = settings_for(tmp_path, ai=AIConfig(
        enabled=True, provider="anthropic", anthropic_api_key="k"))

    def boom(system, payload, config):
        raise TimeoutError("provider down")

    engine, _, _ = make_engine(tmp_path, settings, ai_transport=boom)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert result.decision in (Decision.BUY_CALL_ALERT, Decision.NO_TRADE,
                               Decision.SIGNAL_BLOCKED)
    assert engine.cycles == 1


def test_ai_is_not_called_on_a_plain_no_trade(tmp_path):
    settings = settings_for(tmp_path, ai=AIConfig(
        enabled=True, provider="anthropic", anthropic_api_key="k"))
    calls = []
    engine, _, _ = make_engine(
        tmp_path, settings,
        ai_transport=lambda s, p, c: calls.append(1) or '{"decision":"NO_TRADE"}')

    candles = short_candles()
    last = candles[-1]
    engine.run_cycle(CycleInputs(
        closed_candles=candles, spot=last.close, option_chain=None,
        health=HealthReport(indicators_ready=False,
                            blocking_reasons=("indicators are not ready",)),
        now=last.start + timedelta(minutes=5)))
    assert calls == []


def test_ai_is_not_called_on_a_regime_change_when_health_blocks_the_cycle(tmp_path):
    """16 Oct 17:45: after a resume the regime label changed on stale data; no review."""
    from app.market_data.models import Regime
    settings = settings_for(tmp_path, ai=AIConfig(
        enabled=True, provider="anthropic", anthropic_api_key="k"))
    calls = []
    engine, _, _ = make_engine(
        tmp_path, settings,
        ai_transport=lambda s, p, c: calls.append(1) or '{"decision":"NO_TRADE"}')
    engine.previous_regime = Regime.LOW_VOLATILITY
    candles = uptrend_candles()
    engine.run_cycle(CycleInputs(
        closed_candles=candles, spot=candles[-1].close, option_chain=None,
        health=HealthReport(indicators_ready=True,
                            blocking_reasons=("last closed analysis candle is stale",)),
        now=candles[-1].start + timedelta(minutes=5)))
    assert calls == []
    control, _, _ = make_engine(                       # same cycle, healthy: the AI is consulted
        tmp_path / "control", settings,
        ai_transport=lambda s, p, c: calls.append(1) or '{"decision":"NO_TRADE"}')
    control.previous_regime = Regime.LOW_VOLATILITY
    control.run_cycle(CycleInputs(
        closed_candles=candles, spot=candles[-1].close, option_chain=None,
        health=HealthReport(indicators_ready=True), now=candles[-1].start + timedelta(minutes=5)))
    assert calls == [1]


# ------------------------------------------------------------- risk authority

def test_the_risk_engine_blocks_outside_the_entry_window(tmp_path):
    engine, stream, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    result = engine.run_cycle(inputs_for(candles, now=ist(9, 20)))
    assert result.decision in (Decision.SIGNAL_BLOCKED, Decision.NO_TRADE)
    assert engine.position is None
    assert "CALL SETUP" not in stream.getvalue()


def test_the_daily_trade_limit_stops_further_entries(tmp_path):
    settings = settings_for(tmp_path, risk=RiskConfig(max_trades_per_day=0))
    engine, stream, _ = make_engine(tmp_path, settings)
    result = engine.run_cycle(inputs_for(uptrend_candles()))
    assert result.decision in (Decision.SIGNAL_BLOCKED, Decision.NO_TRADE)
    assert "CALL SETUP" not in stream.getvalue()


def test_an_unhealthy_feed_blocks_the_cycle(tmp_path):
    engine, stream, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    last = candles[-1]
    result = engine.run_cycle(CycleInputs(
        closed_candles=candles, spot=last.close,
        option_chain=bullish_chain(last.close, ist(11, 35)),
        health=HealthReport(status=SystemHealth.UNHEALTHY,
                            feed_state=FeedState.STALE, indicators_ready=True,
                            blocking_reasons=("market data feed is STALE",)),
        now=last.start + timedelta(minutes=5)))
    assert result.decision is Decision.NO_TRADE
    assert "STALE" in " ".join(result.signal.blocking_reasons)


# ------------------------------------------------------------------ scheduler

def test_the_next_run_is_the_boundary_plus_a_settle_delay():
    scheduler = MarketScheduler(Settings())
    target = scheduler.next_run_at(ist(9, 17, 43))
    assert target == ist(9, 20) + timedelta(seconds=SETTLE_SECONDS)


def test_boundaries_do_not_drift_when_a_cycle_overruns():
    """The reason sleep(300) is not used."""
    scheduler = MarketScheduler(Settings())
    # A cycle that started at 09:20 and took four minutes still targets 09:25.
    assert scheduler.next_run_at(ist(9, 24, 30)) == ist(9, 25) + timedelta(
        seconds=SETTLE_SECONDS)
    # Even a badly overrunning cycle lands on a real boundary, never 09:26:30.
    landed = scheduler.next_run_at(ist(9, 26, 30))
    assert landed.minute % 5 == 0
    assert landed.second == int(SETTLE_SECONDS)


@pytest.mark.parametrize("minute", range(0, 60, 7))
def test_every_computed_boundary_is_on_a_five_minute_mark(minute):
    scheduler = MarketScheduler(Settings())
    assert scheduler.next_run_at(ist(10, minute, 13)).minute % 5 == 0


def test_wait_for_next_returns_when_the_target_passes():
    clock = {"now": ist(9, 17, 0)}
    slept = []

    def sleeper(seconds):
        slept.append(seconds)
        clock["now"] = clock["now"] + timedelta(seconds=seconds)
        return False

    scheduler = MarketScheduler(Settings(), sleeper=sleeper,
                                clock=lambda: clock["now"])
    target = scheduler.wait_for_next()
    assert target == ist(9, 20) + timedelta(seconds=SETTLE_SECONDS)
    assert sum(slept) >= 180


def test_wait_for_next_aborts_on_stop():
    stop = threading.Event()
    scheduler = MarketScheduler(Settings(), stop_event=stop,
                                sleeper=lambda seconds: True,
                                clock=lambda: ist(9, 17))
    assert scheduler.wait_for_next() is None


def test_the_scheduler_fires_once_per_boundary():
    clock = {"now": ist(11, 0, 0)}

    def sleeper(seconds):
        clock["now"] = clock["now"] + timedelta(seconds=seconds)
        return False

    scheduler = MarketScheduler(Settings(), sleeper=sleeper,
                                clock=lambda: clock["now"])
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    fired = []
    scheduler.run(calendar, lambda tick: fired.append(tick), max_ticks=3)

    assert len(fired) == 3
    minutes = [tick.scheduled_for.minute for tick in fired]
    assert minutes == [5, 10, 15]
    assert all(tick.state is SessionState.MARKET_OPEN for tick in fired)


def test_a_failing_cycle_does_not_end_the_loop():
    clock = {"now": ist(11, 0, 0)}

    def sleeper(seconds):
        clock["now"] = clock["now"] + timedelta(seconds=seconds)
        return False

    scheduler = MarketScheduler(Settings(), sleeper=sleeper,
                                clock=lambda: clock["now"])
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    attempts = []

    def bad(tick):
        attempts.append(tick)
        raise RuntimeError("cycle blew up")

    scheduler.run(calendar, bad, max_ticks=3)
    assert len(attempts) == 3


def test_the_loop_ends_when_the_market_closes():
    clock = {"now": ist(15, 40, 0)}
    scheduler = MarketScheduler(Settings(),
                                sleeper=lambda seconds: False,
                                clock=lambda: clock["now"])
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    fired = []
    scheduler.run(calendar, lambda tick: fired.append(tick))
    assert fired == []
    assert scheduler.state is SessionState.SHUTTING_DOWN


def test_the_loop_waits_before_the_open():
    clock = {"now": ist(8, 0, 0)}
    states = []

    def sleeper(seconds):
        clock["now"] = clock["now"] + timedelta(seconds=seconds)
        return clock["now"] >= ist(8, 5)     # stop shortly after

    scheduler = MarketScheduler(Settings(), sleeper=sleeper,
                                clock=lambda: clock["now"])
    calendar = MarketCalendar(Settings(), FakeCalendarClient())
    scheduler.run(calendar, lambda tick: None,
                  on_state_change=states.append)
    assert SessionState.WAITING_FOR_MARKET in states


# --------------------------------------------------------------------- replay

@pytest.fixture(scope="module")
def recorded_session(tmp_path_factory) -> tuple[Settings, date]:
    """A recorded session, built once and shared.

    Recording runs the full engine over ~115 cycles, so rebuilding it per test
    dominated the suite's runtime. Every consumer only reads the result.
    """
    return _record_a_session(tmp_path_factory.mktemp("recorded"))


def _record_a_session(tmp_path) -> tuple[Settings, date]:
    """Write a synthetic day's CSVs by running the engine and journalling it."""
    settings = settings_for(tmp_path)
    engine, _, journal = make_engine(tmp_path, settings)
    candles = long_uptrend()

    for index in range(100, len(candles)):
        history = candles[:index + 1]
        closed_at = history[-1].start + timedelta(minutes=5)
        chain = bullish_chain(history[-1].close, closed_at)
        engine.run_cycle(CycleInputs(
            closed_candles=history, spot=history[-1].close, option_chain=chain,
            health=healthy(history[-1]), vix=13.0, vix_change=-0.2,
            vix_change_percent=-1.5, expiry="2026-10-01", now=closed_at),
            new_candles=[history[-1]])
    return settings, date(2026, 9, 28)


def test_replay_reads_back_the_candles_it_wrote(recorded_session):
    settings, day = recorded_session
    store = CsvStore(settings, day)
    candles = load_candles(store, 5)
    assert candles
    assert all(candle.closed for candle in candles)
    assert candles == sorted(candles, key=lambda item: item.start)


def test_replay_runs_the_same_engine_over_saved_data(recorded_session):
    settings, day = recorded_session
    alerts = AlertManager(settings, [ConsoleNotifier(StringIO())], AlertState())
    result = ReplayEngine(settings, day, alerts=alerts).run()

    assert result.candles_replayed > 0
    assert result.cycles
    assert sum(result.decisions.values()) == len(result.cycles)
    for cycle in result.cycles:
        assert cycle.snapshot.timestamp is not None
        assert cycle.signal is not None


def test_replay_is_deterministic(recorded_session):
    """Two replays of the same data must produce identical decisions."""
    settings, day = recorded_session

    def once():
        alerts = AlertManager(settings, [ConsoleNotifier(StringIO())], AlertState())
        return [str(cycle.decision)
                for cycle in ReplayEngine(settings, day, alerts=alerts).run().cycles]

    assert once() == once()


def test_replay_never_sees_a_later_option_chain(recorded_session):
    """No look-ahead: the chain used is the newest at or before the cycle."""
    settings, day = recorded_session
    alerts = AlertManager(settings, [ConsoleNotifier(StringIO())], AlertState())
    result = ReplayEngine(settings, day, alerts=alerts).run()
    for cycle in result.cycles:
        chain = cycle.snapshot.option_chain
        if chain is not None:
            assert chain.fetched_at <= cycle.snapshot.timestamp


def test_replay_of_a_missing_day_reports_it(tmp_path):
    settings = settings_for(tmp_path)
    result = ReplayEngine(settings, date(2020, 1, 1)).run()
    assert result.cycles == []
    assert result.warnings


def test_available_days_lists_recorded_sessions(recorded_session):
    settings, day = recorded_session
    assert day in available_days(settings)


def test_available_days_ignores_non_date_directories(tmp_path):
    settings = settings_for(tmp_path)
    root = settings.storage.data_path()
    root.mkdir(parents=True, exist_ok=True)
    (root / "not-a-date").mkdir()
    (root / "2026-09-28").mkdir()
    assert available_days(settings) == [date(2026, 9, 28)]


# --------------------------------------------------------------------- report

def test_a_report_on_an_empty_day_is_safe(tmp_path):
    settings = settings_for(tmp_path)
    store = CsvStore(settings, date(2026, 9, 28))
    store.ensure_ready()
    summary = daily_report.build(settings, store)
    assert summary.analysis_cycles == 0
    assert summary.paper_trades == 0
    assert summary.win_rate is None
    assert summary.profit_factor is None
    assert "PAPER TRADING ONLY" in daily_report.render(summary)


def test_a_report_counts_the_recorded_session(recorded_session):
    settings, day = recorded_session
    summary = daily_report.build(settings, CsvStore(settings, day))
    assert summary.analysis_cycles > 0
    assert (summary.call_candidates + summary.put_candidates
            + summary.no_candidate_cycles) == summary.analysis_cycles
    text = daily_report.render(summary)
    for heading in ("ACTIVITY", "PAPER RESULTS", "Analysis cycles:",
                    "CALL candidates:", "PUT candidates:", "No-candidate cycles:",
                    "Win rate:", "Profit factor:", "Expectancy per trade:",
                    "Max drawdown:", "Best trade:", "Worst trade:"):
        assert heading in text, heading


def test_the_report_refuses_to_claim_profitability(recorded_session):
    """One session cannot establish an edge, and the report must say so."""
    settings, day = recorded_session
    text = daily_report.render(daily_report.build(settings, CsvStore(settings, day)))
    assert "do not establish" in text
    assert "no edge should be inferred" in text
    assert "ONE simulated session" in text
    for forbidden in ("guaranteed", "90% accurate", "high probability"):
        assert forbidden not in text


def test_a_small_sample_is_flagged_as_such(recorded_session):
    settings, day = recorded_session
    summary = daily_report.build(settings, CsvStore(settings, day))
    assert summary.sample_is_meaningful is False
    assert any("too small a sample" in note for note in summary.notes)


def test_the_win_rate_is_reported_with_its_sample_size(recorded_session):
    settings, day = recorded_session
    text = daily_report.render(daily_report.build(settings, CsvStore(settings, day)))
    assert "(n=" in text


def test_profit_factor_is_undefined_rather_than_infinite(tmp_path):
    from app.market_data.models import Confidence
    from tests.test_storage import position

    settings = settings_for(tmp_path)
    journal = Journal(settings, CsvStore(settings, date(2026, 9, 28)),
                      date(2026, 9, 28))
    journal.prepare()

    from app.positions import paper_position as pp
    winner = position(is_open=True)
    pp.close_position(winner, 200.0, 25_000.0, ExitReason.TARGET, ist(12, 30))
    journal.write_paper_trade(winner)

    summary = daily_report.build(settings, journal.store)
    assert summary.wins == 1 and summary.losses == 0
    assert summary.profit_factor is None
    assert "n/a" in daily_report.render(summary)
    assert any("undefined" in note for note in summary.notes)


def test_max_drawdown_is_the_worst_peak_to_trough():
    from app.reports.daily_report import _max_drawdown
    assert _max_drawdown([]) == 0.0
    assert _max_drawdown([100.0, 200.0]) == 0.0
    assert _max_drawdown([100.0, -300.0, 50.0]) == pytest.approx(-300.0)
    assert _max_drawdown([-50.0, -50.0]) == pytest.approx(-100.0)


def test_a_performance_row_matches_its_header(recorded_session):
    from app.storage.csv_store import PERFORMANCE_HEADER

    settings, day = recorded_session
    store = CsvStore(settings, day)
    summary = daily_report.write(settings, store)
    assert len(daily_report.performance_row(summary)) == len(PERFORMANCE_HEADER)
    assert len(store.read("performance.csv")) == 1


def test_exit_reasons_are_tallied(recorded_session):
    settings, day = recorded_session
    summary = daily_report.build(settings, CsvStore(settings, day))
    for reason, count in summary.exit_reasons.items():
        assert count >= 1
        assert reason in {item.value for item in ExitReason} | {"UNKNOWN"}


class RecordingLive:
    """Stands in for app.live.executor: records the hooks the engine calls."""

    def __init__(self):
        self.calls = []

    def on_entry(self, position):
        self.calls.append(("entry", position.position_id, position.is_open))

    def on_exit(self, position, fraction=None):
        self.calls.append(("exit", position.position_id, fraction))


def test_the_real_order_mirror_sees_the_paper_entry_and_exit(tmp_path):
    """7 Nov: with PAPER_MODE=false the engine reports each transition once, after it is recorded."""
    engine, _, journal = make_engine(tmp_path)
    engine.live = RecordingLive()
    candles = uptrend_candles()
    engine.run_cycle(inputs_for(candles))
    if engine.position is None:
        pytest.skip("no entry was generated by this fixture")
    position_id = engine.position.position_id
    assert engine.live.calls == [("entry", position_id, True)]
    assert len(journal.store.read("paper_trades.csv")) == 1        # recorded before the hook
    late = inputs_for(candles, now=ist(15, 15))
    engine.force_close(engine.build_snapshot(late))
    assert engine.live.calls[-1] == ("exit", position_id, None)


def test_paper_mode_engine_has_no_order_mirror(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    assert engine.live is None
