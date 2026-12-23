"""DIRECTIONAL_FIXES: off changes nothing; on, each rule argues in the direction it describes."""

from dataclasses import replace

import pytest

from app.analysis import evidence
from app.config.settings import Settings, StrategyConfig, load_settings
from app.indicators import structure as structure_module
from app.market_data.models import (
    Direction, ExitAction, ExitReason, MarketStructure, OIInterpretation as OI, Regime, StructureSnapshot,
)
from app.options.option_metrics import directional_bias
from app.positions import exit_engine
from tests.test_engine import CycleInputs, bullish_chain, healthy, make_engine, settings_for, uptrend_candles
from tests.test_indicators import CONFIG, bars
from tests.test_positions import make_position, snapshot

OFF, ON = StrategyConfig(), StrategyConfig(directional_fixes=True)
FIXED = Settings(strategy=ON)


def bias(call=OI.INCONCLUSIVE, put=OI.INCONCLUSIVE, fixed=False, **over):
    values = dict(pcr_oi=None, pcr_change=None, max_call_add=None, max_put_add=None, call_add_value=None,
                  put_add_value=None, spot=25_000.0)
    values.update(over)
    return directional_bias(call, put, directional_fixes=fixed, **values)[0]


def test_it_is_off_by_default_and_read_from_the_environment(tmp_path):
    assert OFF.directional_fixes is False
    env = tmp_path / ".env"
    env.write_text("DIRECTIONAL_FIXES=True\n", encoding="utf-8")
    assert load_settings(env_file=env, environ={}).strategy.directional_fixes is True


def test_short_covering_points_the_way_the_writers_are_leaving():
    both = dict(call=OI.SHORT_COVERING, put=OI.LONG_BUILDUP)        # +/-0.5 against 1.0 bearish
    assert bias(**both) == bias(**both, fixed=True) == "BEARISH"
    # Two half votes: ATM calls being covered while puts are written into support.
    tied = dict(call=OI.SHORT_COVERING, put=OI.SHORT_BUILDUP, max_call_add=25_100.0, call_add_value=9.0)
    assert bias(**tied) == "BEARISH"                                # original: covering counted as bearish
    assert bias(**tied, fixed=True) == "BULLISH"
    tied = dict(put=OI.SHORT_COVERING, call=OI.SHORT_BUILDUP, max_put_add=24_900.0, put_add_value=9.0)
    assert bias(**tied) == "BULLISH"
    assert bias(**tied, fixed=True) == "BEARISH"


def failed_side(structure, config):
    collector = evidence._Collector()
    evidence._structure_evidence(collector, structure, Regime.RANGE, config)
    return [i.side for i in collector.items if i.name.startswith("failed")]


@pytest.mark.parametrize("kind", [MarketStructure.RANGE, MarketStructure.LH_LL, MarketStructure.HH_HL])
def test_a_failed_breakout_is_scored_against_the_side_that_failed(kind):
    up = StructureSnapshot(structure=kind, failed_breakout=True, failed_breakout_up=True)
    down = StructureSnapshot(structure=kind, failed_breakout=True, failed_breakout_down=True)
    assert failed_side(up, ON) == ["BEARISH"] and failed_side(down, ON) == ["BULLISH"]
    assert failed_side(up, OFF) == failed_side(down, OFF)           # original: cannot tell them apart


def test_the_classifier_reports_which_side_failed():
    candles = bars([100.0, 105.0, 120.0, 108.0, 104.0, 110.0, 112.0])
    candles[-1].high, candles[-1].close = 130.0, 112.0
    found = structure_module.classify(candles, CONFIG, atr=2.0)
    assert (found.failed_breakout, found.failed_breakout_up, found.failed_breakout_down) == (True, True, False)


@pytest.mark.parametrize("direction,against", [(Direction.CALL, "up"), (Direction.PUT, "down")])
def test_only_a_failure_against_the_position_exits_it(direction, against):
    call = direction is Direction.CALL
    base = snapshot(bias="BULLISH" if call else "BEARISH", structure=MarketStructure.RANGE,
                    vwap=24_900.0, histogram=6.0 if call else -6.0)
    for side in ("up", "down"):
        market = replace(base, structure=replace(base.structure, failed_breakout=True,
                                                 **{f"failed_breakout_{side}": True}))
        position = make_position(direction, stop_premium=None)
        decision = exit_engine.evaluate(position, market, 118.0, FIXED)
        assert (decision.reason is ExitReason.STRUCTURE_INVALIDATED) == (side == against)
        assert exit_engine.evaluate(position, market, 118.0, Settings()).reason is ExitReason.STRUCTURE_INVALIDATED


def test_put_writing_just_below_exits_a_put_as_call_writing_overhead_exits_a_call():
    base = snapshot(bias="BEARISH", structure=MarketStructure.RANGE, vwap=24_900.0, histogram=-6.0)
    market = replace(base, option_metrics=replace(base.option_metrics, put_oi_interpretation=OI.SHORT_BUILDUP,
                                                  put_support=base.spot - 10))
    position = make_position(Direction.PUT, stop_premium=None)
    assert exit_engine.evaluate(position, market, 118.0, FIXED).reason is ExitReason.OPTION_CHAIN_REVERSAL
    assert exit_engine.evaluate(position, market, 118.0, Settings()).action is ExitAction.HOLD


def test_the_comparison_script_reads_recorded_cycles_and_changes_nothing(tmp_path, monkeypatch, capsys):
    from scripts import check_directional_fixes as script
    settings = settings_for(tmp_path)
    made = make_engine(tmp_path, settings=settings)
    engine = made[0] if isinstance(made, tuple) else made
    candles = uptrend_candles()
    now = candles[-1].start + (candles[-1].start - candles[-2].start)
    inputs = CycleInputs(closed_candles=candles, spot=candles[-1].close,
                         option_chain=bullish_chain(candles[-1].close, now), health=healthy(candles[-1]),
                         vix=13.0, expiry="2026-10-01", now=now)
    engine.run_cycle(inputs)
    root = settings.storage.data_path()
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    monkeypatch.setattr(script, "load_settings", lambda: settings)
    assert script.main(["--date", now.date().isoformat()]) == 0
    text = capsys.readouterr().out
    assert "1 cycles" in text and "unreadable 0" in text
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
