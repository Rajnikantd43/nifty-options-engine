from dataclasses import replace
import pytest

from app.config.settings import Settings, StrategyConfig, ConfigurationError
from app.market_data.models import Level, LevelSet, MarketStructure, Regime, Candidate, AIDecision
from app.replay.flexibility import evaluate
from tests.test_signals import decide, bullish_technical, wide_structure, bullish_chain


def test_relaxed_room_only_applies_to_matching_breakout():
    levels = LevelSet(levels=(Level(price=24924, kind="RESISTANCE", source="test", weight=1, evidence="test"),))
    flexible = Settings(strategy=StrategyConfig(breakout_min_room_atr=0.5))
    args = dict(technical=bullish_technical(), chain=bullish_chain(), levels=levels,
                regime=Regime.TRENDING_UP)
    strict = decide(**args, structure=wide_structure(MarketStructure.BREAKOUT_UP))
    relaxed = decide(**args, structure=wide_structure(MarketStructure.BREAKOUT_UP), settings=flexible)
    ordinary = decide(**args, structure=wide_structure(MarketStructure.HH_HL), settings=flexible)
    assert strict.candidate is Candidate.NO_TRADE
    assert relaxed.candidate is Candidate.CALL_CANDIDATE
    assert ordinary.candidate is Candidate.NO_TRADE


@pytest.mark.parametrize("value", [0, 0.49, 0.81, float("nan")])
def test_breakout_clearance_is_bounded(value):
    with pytest.raises(ConfigurationError):
        Settings(strategy=StrategyConfig(breakout_min_room_atr=value))


def test_offline_experiment_does_not_mutate_settings_or_journal(tmp_path):
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    engine, _, journal = make_engine(tmp_path)
    original = engine.settings
    before = journal.store.row_count("signals.csv")
    result = evaluate(inputs_for(uptrend_candles()), original, 65, AIDecision(), False,
                      rr=1.3, breakout_room=0.5)
    assert result["decision"]
    assert engine.settings is original
    assert original.risk.min_reward_risk == 1.5
    assert original.strategy.breakout_min_room_atr == 0.8
    assert journal.store.row_count("signals.csv") == before
