"""P0 data-quality gate (11 Nov 2026): incomplete decision candles block entries, never exits."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.market_data.candle_builder import CandleBuilder
from app.market_data.candle_quality import CandleQualityGate, assess
from app.market_data.models import Candle, FeedState, HealthReport, SystemHealth, Tick

IST = timezone(timedelta(hours=5, minutes=30))
KEY = "NSE_INDEX|Nifty 50"
START = datetime(2026, 11, 11, 11, 50, tzinfo=IST)


def bar(start=START, interval=5, o=100.0, h=101.0, l=99.0, c=100.5, ticks=300, closed=True):
    return Candle(instrument_key=KEY, start=start, interval_minutes=interval, open=o, high=h, low=l, close=c,
                  volume=0, turnover=0.0, tick_count=ticks, closed=closed)


def minutes(start=START, skip=(), empty=()):
    out = []
    for i in range(5):
        if i in skip:
            continue
        o = 100.0 if i == 0 else 100.2
        c = 100.5 if i == 4 else 100.2
        out.append(bar(start + timedelta(minutes=i), 1, o, 101.0 if i == 2 else 100.6, 99.0 if i == 3 else 99.8, c,
                       ticks=0 if i in empty else 60))
    return out


FULL = (START + timedelta(seconds=1), START + timedelta(minutes=5, seconds=-1), 2.0)
OK = dict(connected_since=START - timedelta(hours=2), live_since=START - timedelta(hours=3),
          interval_minutes=5, max_silence_seconds=20.0)


def test_a_complete_live_candle_passes():
    assert assess(bar(), minutes(), FULL, **OK) == ()


@pytest.mark.parametrize("change, fragment", [
    (dict(skip=(0,)), "minute bars missing or empty: 11:50"),
    (dict(empty=(2,)), "minute bars missing or empty: 11:52"),
])
def test_missing_or_empty_minutes_block(change, fragment):
    reasons = assess(bar(), minutes(**change), FULL, **OK)
    assert any(fragment in r for r in reasons)


def test_unobserved_seeded_bar_is_unverified():
    assert "unverified" in assess(bar(), minutes(), None, **OK)[0]


def test_reconnect_inside_the_bar_blocks():
    reasons = assess(bar(), minutes(), FULL, **{**OK, "connected_since": START + timedelta(seconds=94)})
    assert any("(re)connected at 11:51:34" in r for r in reasons)


def test_engine_started_after_the_bar_began_blocks():
    reasons = assess(bar(), minutes(), FULL, **{**OK, "live_since": START + timedelta(seconds=30)})
    assert any("before the engine was live" in r for r in reasons)


@pytest.mark.parametrize("cover, fragment", [
    ((START + timedelta(seconds=40), START + timedelta(minutes=5, seconds=-1), 1.0), "first tick 40s after"),
    ((START + timedelta(seconds=1), START + timedelta(minutes=4, seconds=20), 1.0), "last tick 40s before"),
    ((START + timedelta(seconds=1), START + timedelta(minutes=5, seconds=-1), 95.0), "95s without ticks"),
])
def test_tick_silences_block(cover, fragment):
    assert any(fragment in r for r in assess(bar(), minutes(), cover, **OK))


def test_ohlc_disagreement_with_minutes_blocks():
    reasons = assess(bar(o=117.4, h=117.4), minutes(), FULL, **OK)
    assert any("disagrees with its minute bars" in r and "O=17.40" in r for r in reasons)


@pytest.mark.parametrize("candle", [
    bar(start=START.replace(tzinfo=None)), bar(start=START + timedelta(minutes=1)), bar(closed=False),
    bar(start=START.astimezone(timezone.utc)),
])
def test_bad_timestamps_block(candle):
    assert "invalid timestamp" in assess(candle, minutes(), FULL, **OK)[0]


def test_invalid_ohlc_and_zero_ticks_block():
    reasons = assess(bar(l=101.5, ticks=0), minutes(), FULL, **OK)
    assert any("OHLC is invalid" in r for r in reasons) and any("no ticks" in r for r in reasons)


def test_gate_logs_one_rejection_and_one_recovery():
    events = []
    gate = CandleQualityGate(journal_event=lambda level, source, msg: events.append((level, msg)))
    bad = minutes(skip=(0,))
    assert gate.check(bar(), bad, FULL, **OK) and gate.check(bar(), bad, FULL, **OK)    # same bar twice
    nxt = START + timedelta(minutes=5)
    assert gate.check(bar(start=nxt), minutes(start=nxt),
                      (nxt + timedelta(seconds=1), nxt + timedelta(minutes=5, seconds=-1), 1.0), **OK) == ()
    assert [e[0] for e in events] == ["WARNING", "INFO"]
    assert "re-enabled" in events[1][1] and "blocked since the 11:50 bar" in events[1][1]


def test_builder_coverage_records_first_last_and_longest_silence():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    for seconds in (2, 3, 50, 51):
        builder.add_tick(Tick(instrument_key=KEY, last_price=100.0, timestamp=START + timedelta(seconds=seconds)))
    first, last, silence = builder.coverage(START)
    assert first == START + timedelta(seconds=2) and last == START + timedelta(seconds=51) and silence == 47.0
    builder.seed([bar(start=START - timedelta(minutes=5))])
    assert builder.coverage(START - timedelta(minutes=5)) is None             # seeded: never verified


def test_health_report_blocks_only_while_the_market_is_open():
    from app.config.settings import load_settings
    from app.market_data.data_health import HealthMonitor
    monitor = HealthMonitor(load_settings())
    monitor.ai_available = True
    kwargs = dict(feed_state=FeedState.CONNECTED, underlying_updated_at=START + timedelta(minutes=5),
                  option_chain_updated_at=START + timedelta(minutes=5), vix_updated_at=START + timedelta(minutes=5),
                  last_closed_candle=bar(), indicators_ready=True, reference=START + timedelta(minutes=5, seconds=2))
    blocked = monitor.report(market_open=True, candle_quality_reasons=("CANDLE_QUALITY: x",), **kwargs)
    assert "CANDLE_QUALITY: x" in blocked.blocking_reasons and not blocked.may_signal
    assert "CANDLE_QUALITY: x" not in monitor.report(market_open=False, candle_quality_reasons=("CANDLE_QUALITY: x",),
                                                     **kwargs).blocking_reasons
    # A passing gate changes nothing: identical report to one built without the parameter.
    assert monitor.report(market_open=True, candle_quality_reasons=(), **kwargs) == monitor.report(market_open=True, **kwargs)


def _quality_blocked(health):
    return replace(health, status=SystemHealth.UNHEALTHY,
                   blocking_reasons=health.blocking_reasons + ("CANDLE_QUALITY: minute bars missing or empty: 11:50",))


def test_quality_block_prevents_the_entry_the_same_inputs_would_open(tmp_path):
    from tests.test_engine import inputs_for, make_engine, uptrend_candles
    candles = uptrend_candles()
    engine, _, _ = make_engine(tmp_path / "a")
    engine.run_cycle(inputs_for(candles))
    if engine.position is None:
        pytest.skip("no entry was generated by this fixture")
    blocked_engine, _, _ = make_engine(tmp_path / "b")
    inputs = inputs_for(candles)
    blocked_engine.run_cycle(replace(inputs, health=_quality_blocked(inputs.health)))
    assert blocked_engine.position is None


def test_quality_block_never_stops_a_stop_loss_exit(tmp_path):
    from app.engine.analysis_engine import Decision
    from tests.test_engine import UNDERLYING, inputs_for, make_engine, uptrend_candles
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    engine.run_cycle(inputs_for(candles))
    if engine.position is None:
        pytest.skip("no entry was generated by this fixture")
    crash = engine.position.plan.stop - 50.0
    crashed = candles + [Candle(UNDERLYING, candles[-1].start + timedelta(minutes=5), 5, candles[-1].close,
                                candles[-1].close, crash, crash, closed=True)]
    inputs = inputs_for(crashed)
    result = engine.run_cycle(replace(inputs, health=_quality_blocked(inputs.health)))
    assert result.decision is Decision.EXIT_ALERT and engine.position is None


DATA = Path(__file__).resolve().parents[1] / "data"
LOG = Path(__file__).resolve().parents[1] / "logs" / "app.log"
INCIDENTS = {"2026-10-14": {"11:45", "14:30"}, "2026-10-15": {"12:15", "12:30", "12:35", "12:45", "14:40"},
             "2026-10-19": {"11:40"}, "2026-10-21": {"10:50", "14:45"}, "2026-11-11": {"11:50"}}


@pytest.mark.skipif(not (DATA.exists() and LOG.exists()), reason="recorded sessions not on this machine")
@pytest.mark.parametrize("day", sorted(INCIDENTS))
def test_replay_blocks_every_known_incomplete_candle(day):
    from research.overnight.candle_gate_replay import replay_day
    result = replay_day(DATA, LOG, day)
    blocked = {s["slot"] for s in result["blocked_slots"]}
    assert INCIDENTS[day] <= blocked
    for slot in result["blocked_slots"]:
        assert slot["reasons"] and all(r.startswith("CANDLE_QUALITY") for r in slot["reasons"])
