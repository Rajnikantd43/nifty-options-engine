"""Regime, evidence scoring and the three-way deterministic decision."""

import pytest

from app.analysis import evidence as evidence_module
from app.analysis import regime as regime_module
from app.analysis import signal_engine
from app.config.settings import Settings, StrategyConfig
from app.market_data.models import (
    Candidate, Confidence, HealthReport, Level, LevelSet, MarketStructure,
    OIInterpretation, OptionMetrics, Regime, StructureSnapshot, SystemHealth,
    TechnicalSnapshot, VolatilityBand, VolatilitySnapshot,
)

from tests.conftest import ist


SPOT = 24_900.0
CONFIG = StrategyConfig()
SETTINGS = Settings()


def healthy() -> HealthReport:
    return HealthReport(status=SystemHealth.HEALTHY, indicators_ready=True,
                        blocking_reasons=())


def bullish_technical(**overrides) -> TechnicalSnapshot:
    base = dict(
        ema_fast=24_920.0, ema_mid=24_890.0, ema_slow=24_840.0, vwap=24_870.0,
        rsi=62.0, macd=18.0, macd_signal=12.0, macd_histogram=6.0, atr=40.0,
        day_high=24_930.0, day_low=24_800.0, previous_day_high=25_050.0,
        previous_day_low=24_700.0, distance_from_vwap=30.0,
        distance_from_vwap_atr=0.75, relative_volume=None,
        candles_used=120, ready=True, missing=(),
    )
    base.update(overrides)
    return TechnicalSnapshot(**base)


def bearish_technical(**overrides) -> TechnicalSnapshot:
    base = dict(
        ema_fast=24_860.0, ema_mid=24_900.0, ema_slow=24_960.0, vwap=24_940.0,
        rsi=36.0, macd=-18.0, macd_signal=-11.0, macd_histogram=-7.0, atr=40.0,
        day_high=25_000.0, day_low=24_880.0, previous_day_high=25_100.0,
        previous_day_low=24_750.0, distance_from_vwap=-40.0,
        distance_from_vwap_atr=-1.0, relative_volume=None,
        candles_used=120, ready=True, missing=(),
    )
    base.update(overrides)
    return TechnicalSnapshot(**base)


def wide_structure(kind=MarketStructure.HH_HL, **overrides) -> StructureSnapshot:
    base = dict(structure=kind, range_high=25_050.0, range_low=24_700.0,
                last_swing_high=24_940.0, last_swing_low=24_780.0)
    base.update(overrides)
    return StructureSnapshot(**base)


def roomy_levels() -> LevelSet:
    return LevelSet(levels=(
        Level(24_700.0, "SUPPORT", "previous day low", 3.0, "prior session low"),
        Level(25_100.0, "RESISTANCE", "previous day high", 3.0, "prior session high"),
    ))


def bullish_chain() -> OptionMetrics:
    return OptionMetrics(
        atm_strike=24_900.0, total_call_oi=2_000_000.0, total_put_oi=3_000_000.0,
        pcr_oi=1.5, pcr_oi_change=1.6,
        max_put_oi_addition_strike=24_850.0, put_support=24_800.0,
        put_oi_interpretation=OIInterpretation.SHORT_BUILDUP,
        bias="BULLISH", bias_reasons=("ATM puts show writing",), strikes_seen=11,
    )


def bearish_chain() -> OptionMetrics:
    return OptionMetrics(
        atm_strike=24_900.0, total_call_oi=3_000_000.0, total_put_oi=2_000_000.0,
        pcr_oi=0.67, pcr_oi_change=0.6,
        max_call_oi_addition_strike=24_950.0, call_resistance=25_000.0,
        call_oi_interpretation=OIInterpretation.SHORT_BUILDUP,
        bias="BEARISH", bias_reasons=("ATM calls show writing",), strikes_seen=11,
    )


def normal_volatility() -> VolatilitySnapshot:
    return VolatilitySnapshot(vix=13.0, vix_change=-0.2, vix_change_percent=-1.5,
                             atr=40.0, atr_percent=0.16, atm_iv=13.5,
                             band=VolatilityBand.NORMAL, reasons=("VIX 13.00 normal",))


def decide(technical, structure, chain, volatility=None, levels=None,
           regime=None, health=None, settings=SETTINGS):
    volatility = volatility or normal_volatility()
    levels = levels or roomy_levels()
    if regime is None:
        regime, _ = regime_module.classify(technical, structure, volatility, [], settings.strategy)
    return signal_engine.evaluate(
        timestamp=ist(11, 35), spot=SPOT, technical=technical, structure=structure,
        levels=levels, volatility=volatility, option_metrics=chain, regime=regime,
        health=health or healthy(), settings=settings,
    )


# ------------------------------------------------------------------ volatility

@pytest.mark.parametrize("vix,expected", [
    (8.0, VolatilityBand.LOW), (11.0, VolatilityBand.LOW),
    (14.0, VolatilityBand.NORMAL), (19.0, VolatilityBand.HIGH),
    (26.0, VolatilityBand.EXTREME),
])
def test_volatility_bands_follow_configured_thresholds(vix, expected):
    snapshot = regime_module.classify_volatility(
        vix, 0.1, 1.0, None, 40.0, SPOT, 13.0, CONFIG)
    assert snapshot.band is expected
    assert snapshot.reasons


def test_volatility_falls_back_to_atr_when_vix_is_missing():
    snapshot = regime_module.classify_volatility(
        None, None, None, None, 40.0, SPOT, None, CONFIG)
    assert snapshot.band is not VolatilityBand.UNKNOWN
    assert any("unavailable" in reason for reason in snapshot.reasons)


def test_volatility_is_unknown_without_vix_or_atr():
    snapshot = regime_module.classify_volatility(
        None, None, None, None, None, None, None, CONFIG)
    assert snapshot.band is VolatilityBand.UNKNOWN


def test_a_sharp_vix_spike_escalates_the_band():
    snapshot = regime_module.classify_volatility(
        13.0, 1.8, 16.0, 1.5, 40.0, SPOT, 13.0, CONFIG)
    assert snapshot.band is VolatilityBand.HIGH
    assert any("up 16" in reason for reason in snapshot.reasons)


def test_volatility_thresholds_are_configurable():
    config = StrategyConfig(vix_low=5.0, vix_high=9.0, vix_extreme=12.0)
    snapshot = regime_module.classify_volatility(
        13.0, 0.0, 0.0, None, 40.0, SPOT, None, config)
    assert snapshot.band is VolatilityBand.EXTREME


# ---------------------------------------------------------------------- regime

def test_aligned_bullish_conditions_give_trending_up():
    result, reasons = regime_module.classify(
        bullish_technical(), wide_structure(), normal_volatility(), [], CONFIG)
    assert result is Regime.TRENDING_UP
    assert reasons


def test_aligned_bearish_conditions_give_trending_down():
    result, _ = regime_module.classify(
        bearish_technical(), wide_structure(MarketStructure.LH_LL),
        normal_volatility(), [], CONFIG)
    assert result is Regime.TRENDING_DOWN


def test_two_sided_structure_gives_range():
    technical = bullish_technical(ema_fast=24_900.0, ema_mid=24_900.0,
                                  ema_slow=24_900.0, distance_from_vwap_atr=0.0)
    result, _ = regime_module.classify(
        technical, wide_structure(MarketStructure.RANGE), normal_volatility(), [], CONFIG)
    assert result is Regime.RANGE


def test_extreme_volatility_overrides_direction():
    volatility = VolatilitySnapshot(vix=30.0, band=VolatilityBand.EXTREME,
                                    reasons=("VIX 30 extreme",))
    result, reasons = regime_module.classify(
        bullish_technical(), wide_structure(), volatility, [], CONFIG)
    assert result is Regime.HIGH_VOLATILITY
    assert any("overrides" in reason for reason in reasons)


def test_regime_is_uncertain_before_warm_up():
    result, reasons = regime_module.classify(
        TechnicalSnapshot(ready=False, missing=("EMA50",)), wide_structure(),
        normal_volatility(), [], CONFIG)
    assert result is Regime.UNCERTAIN
    assert "warming up" in reasons[0]


def test_regime_helpers_agree_with_classification():
    assert regime_module.favours_trend_following(Regime.TRENDING_UP)
    assert not regime_module.favours_trend_following(Regime.RANGE)
    assert regime_module.is_hostile(Regime.UNCERTAIN)
    assert regime_module.is_hostile(Regime.HIGH_VOLATILITY)
    assert not regime_module.is_hostile(Regime.TRENDING_UP)


# -------------------------------------------------------------------- evidence

def test_evidence_records_every_component_individually():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(), wide_structure(), roomy_levels(),
        normal_volatility(), bullish_chain(), Regime.TRENDING_UP, CONFIG)
    categories = {item.category for item in result.items}
    assert categories >= {"structure", "vwap", "ema", "momentum", "volume",
                          "option_chain", "volatility", "levels"}
    for item in result.items:
        assert item.name and item.detail and item.weight > 0
        assert item.side in {"BULLISH", "BEARISH", "NEUTRAL"}


def test_scores_are_weight_sums_not_probabilities():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(), wide_structure(), roomy_levels(),
        normal_volatility(), bullish_chain(), Regime.TRENDING_UP, CONFIG)
    expected = sum(item.weight for item in result.items if item.side == "BULLISH")
    assert result.bullish_score == pytest.approx(expected)
    assert result.bullish_score > 1.0          # not normalised to 0..1


def test_evidence_weights_are_configurable():
    heavy = StrategyConfig(weight_structure=10.0)
    light = StrategyConfig(weight_structure=0.0)
    args = (SPOT, bullish_technical(), wide_structure(), roomy_levels(),
            normal_volatility(), bullish_chain(), Regime.TRENDING_UP)
    assert (evidence_module.evaluate(*args, heavy).bullish_score
            > evidence_module.evaluate(*args, light).bullish_score)


def test_bullish_conditions_outscore_bearish_ones():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(), wide_structure(), roomy_levels(),
        normal_volatility(), bullish_chain(), Regime.TRENDING_UP, CONFIG)
    assert result.bullish_score > result.bearish_score


def test_bearish_conditions_outscore_bullish_ones():
    result = evidence_module.evaluate(
        SPOT, bearish_technical(), wide_structure(MarketStructure.LH_LL),
        roomy_levels(), normal_volatility(), bearish_chain(), Regime.TRENDING_DOWN, CONFIG)
    assert result.bearish_score > result.bullish_score


def test_a_breakout_scores_lower_inside_a_range_regime():
    """The same structure must not behave identically across regimes."""
    structure = wide_structure(MarketStructure.BREAKOUT_UP)
    args = (SPOT, bullish_technical(), structure, roomy_levels(),
            normal_volatility(), bullish_chain())
    trending = evidence_module.evaluate(*args, Regime.TRENDING_UP, CONFIG)
    ranging = evidence_module.evaluate(*args, Regime.RANGE, CONFIG)
    assert trending.bullish_score > ranging.bullish_score


def test_missing_volume_is_stated_rather_than_omitted():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(relative_volume=None), wide_structure(),
        roomy_levels(), normal_volatility(), bullish_chain(), Regime.TRENDING_UP, CONFIG)
    volume_items = [item for item in result.items if item.category == "volume"]
    assert len(volume_items) == 1
    assert volume_items[0].side == "NEUTRAL"
    assert "no traded volume" in volume_items[0].detail


def test_real_volume_confirms_structure_when_present():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(relative_volume=2.0), wide_structure(),
        roomy_levels(), normal_volatility(), bullish_chain(), Regime.TRENDING_UP, CONFIG)
    volume_items = [item for item in result.items if item.category == "volume"]
    assert volume_items[0].side == "BULLISH"


def test_missing_option_chain_is_recorded_as_neutral():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(), wide_structure(), roomy_levels(),
        normal_volatility(), OptionMetrics(), Regime.TRENDING_UP, CONFIG)
    chain_items = [item for item in result.items if item.category == "option_chain"]
    assert chain_items[0].side == "NEUTRAL"
    assert "unavailable" in chain_items[0].detail


def test_extreme_volatility_cancels_out_in_the_score_but_stays_visible():
    volatility = VolatilitySnapshot(vix=30.0, band=VolatilityBand.EXTREME)
    result = evidence_module.evaluate(
        SPOT, bullish_technical(), wide_structure(), roomy_levels(),
        volatility, bullish_chain(), Regime.HIGH_VOLATILITY, CONFIG)
    items = [item for item in result.items if item.category == "volatility"]
    assert len(items) == 2
    assert {item.side for item in items} == {"BULLISH", "BEARISH"}


def test_summarise_returns_the_heaviest_evidence_first():
    result = evidence_module.evaluate(
        SPOT, bullish_technical(), wide_structure(), roomy_levels(),
        normal_volatility(), bullish_chain(), Regime.TRENDING_UP, CONFIG)
    lines = evidence_module.summarise(result.items, "BULLISH", limit=3)
    assert 1 <= len(lines) <= 3
    assert all(isinstance(line, str) and ":" in line for line in lines)


# --------------------------------------------------------- three-way decision

def test_strong_bullish_evidence_yields_a_call_candidate():
    decision = decide(bullish_technical(), wide_structure(), bullish_chain())
    assert decision.candidate is Candidate.CALL_CANDIDATE
    assert decision.direction is not None and decision.direction.value == "CALL"
    assert decision.reasons


def test_strong_bearish_evidence_yields_a_put_candidate():
    decision = decide(bearish_technical(), wide_structure(MarketStructure.LH_LL),
                      bearish_chain())
    assert decision.candidate is Candidate.PUT_CANDIDATE
    assert decision.direction is not None and decision.direction.value == "PUT"


def test_conflicting_evidence_yields_no_trade():
    """Bullish technicals against a bearish chain must not force a direction."""
    decision = decide(bullish_technical(), wide_structure(MarketStructure.RANGE),
                      bearish_chain())
    assert decision.candidate is Candidate.NO_TRADE
    assert decision.blocking_reasons


def test_no_trade_when_indicators_have_not_warmed_up():
    decision = decide(TechnicalSnapshot(ready=False, missing=("EMA50", "RSI14")),
                      wide_structure(), bullish_chain())
    assert decision.candidate is Candidate.NO_TRADE
    assert any("warmed up" in reason for reason in decision.blocking_reasons)


def test_no_trade_without_an_option_chain():
    decision = decide(bullish_technical(), wide_structure(), OptionMetrics())
    assert decision.candidate is Candidate.NO_TRADE
    assert any("option chain unavailable" in reason for reason in decision.blocking_reasons)


def test_no_trade_when_volatility_is_extreme():
    volatility = VolatilitySnapshot(vix=32.0, band=VolatilityBand.EXTREME,
                                    reasons=("India VIX 32.00 extreme",))
    decision = decide(bullish_technical(), wide_structure(), bullish_chain(),
                      volatility=volatility)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("EXTREME" in reason for reason in decision.blocking_reasons)


def test_no_trade_when_structure_is_unclear():
    decision = decide(bullish_technical(), wide_structure(MarketStructure.UNCLEAR),
                      bullish_chain(), regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("UNCLEAR" in reason for reason in decision.blocking_reasons)


def test_no_trade_when_the_range_is_too_narrow():
    narrow = wide_structure(range_high=24_920.0, range_low=24_890.0)
    decision = decide(bullish_technical(), narrow, bullish_chain(),
                      regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("narrow against ATR" in reason for reason in decision.blocking_reasons)


def test_no_trade_when_the_feed_is_unhealthy():
    blocked = HealthReport(status=SystemHealth.UNHEALTHY,
                           blocking_reasons=("market data feed is STALE",))
    decision = decide(bullish_technical(), wide_structure(), bullish_chain(),
                      health=blocked)
    assert decision.candidate is Candidate.NO_TRADE
    assert "market data feed is STALE" in decision.blocking_reasons


def test_no_trade_with_no_room_to_the_next_level():
    tight = LevelSet(levels=(
        Level(24_910.0, "RESISTANCE", "call OI concentration", 3.0, "heavy call OI"),
        Level(24_600.0, "SUPPORT", "previous day low", 3.0, "prior low"),
    ))
    decision = decide(bullish_technical(), wide_structure(), bullish_chain(),
                      levels=tight, regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("insufficient room" in reason for reason in decision.blocking_reasons)


def test_a_call_setup_is_refused_against_a_downtrend():
    decision = decide(bullish_technical(), wide_structure(), bullish_chain(),
                      regime=Regime.TRENDING_DOWN)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("contradicts a TRENDING_DOWN" in reason for reason in decision.blocking_reasons)


def test_a_put_setup_is_refused_against_an_uptrend():
    decision = decide(bearish_technical(), wide_structure(MarketStructure.LH_LL),
                      bearish_chain(), regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("contradicts a TRENDING_UP" in reason for reason in decision.blocking_reasons)


# Normal volatility gives VIX 13: 24,900 x 13% / sqrt(252) ~= 204 points a day.

def test_expected_daily_move_prefers_atm_iv_over_vix():
    move, source = signal_engine.expected_daily_move(
        SPOT, OptionMetrics(atm_iv=16.0), normal_volatility())
    assert source == "ATM IV"
    assert move == pytest.approx(SPOT * 0.16 / 252 ** 0.5)
    move, source = signal_engine.expected_daily_move(
        SPOT, OptionMetrics(), normal_volatility())
    assert source == "India VIX"
    assert signal_engine.expected_daily_move(
        SPOT, OptionMetrics(), VolatilitySnapshot()) == (None, "")


def test_a_call_at_the_high_of_an_extended_day_is_refused():
    """250 points off the low (1.2x expected) and 10 points under the high."""
    technical = bullish_technical(day_low=24_650.0, day_high=24_910.0)
    decision = decide(technical, wide_structure(), bullish_chain(),
                      regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("chasing an extended move" in reason
               for reason in decision.blocking_reasons)


def test_a_call_after_a_pullback_on_an_extended_day_is_allowed():
    """Trend days continue; a 0.75 ATR pullback is a fresh entry, not a chase."""
    technical = bullish_technical(day_low=24_650.0, day_high=24_930.0)
    decision = decide(technical, wide_structure(), bullish_chain(),
                      regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.CALL_CANDIDATE


def test_a_put_at_the_low_of_an_extended_day_is_refused():
    technical = bearish_technical(day_high=25_150.0, day_low=24_890.0)
    decision = decide(technical, wide_structure(MarketStructure.LH_LL),
                      bearish_chain(), regime=Regime.TRENDING_DOWN)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("chasing an extended move" in reason
               for reason in decision.blocking_reasons)


def test_the_chase_check_can_be_disabled():
    settings = Settings(strategy=StrategyConfig(max_expected_move_used=0.0))
    technical = bullish_technical(day_low=24_650.0, day_high=24_910.0)
    decision = decide(technical, wide_structure(), bullish_chain(),
                      regime=Regime.TRENDING_UP, settings=settings)
    assert decision.candidate is Candidate.CALL_CANDIDATE


def test_the_chase_check_stands_aside_without_volatility_data():
    """No IV and no VIX: the check does not invent an expected move."""
    technical = bullish_technical(day_low=24_650.0, day_high=24_910.0)
    volatility = VolatilitySnapshot(atr=40.0, band=VolatilityBand.NORMAL,
                                    reasons=("VIX unavailable",))
    decision = decide(technical, wide_structure(), bullish_chain(),
                      volatility=volatility, regime=Regime.TRENDING_UP)
    assert not any("chasing" in reason for reason in decision.blocking_reasons)


def test_a_high_minimum_score_suppresses_marginal_setups():
    strict = Settings(strategy=StrategyConfig(signal_min_score=99.0, signal_min_margin=1.0))
    decision = decide(bullish_technical(), wide_structure(), bullish_chain(),
                      settings=strict)
    assert decision.candidate is Candidate.NO_TRADE
    assert any("below the minimum" in reason for reason in decision.blocking_reasons)


def test_scores_are_always_reported_even_on_no_trade():
    decision = decide(bullish_technical(), wide_structure(), OptionMetrics())
    assert decision.candidate is Candidate.NO_TRADE
    assert decision.bullish_score >= 0 and decision.bearish_score >= 0
    assert decision.evidence.items


def test_confidence_describes_evidence_strength_not_probability():
    decision = decide(bullish_technical(), wide_structure(), bullish_chain())
    assert decision.confidence in (Confidence.LOW, Confidence.MODERATE, Confidence.HIGH)
    assert str(decision.confidence) in {"LOW", "MODERATE", "HIGH"}
    assert "%" not in str(decision.confidence)


def test_supporting_and_conflicting_evidence_is_split_by_direction():
    decision = decide(bullish_technical(), wide_structure(), bullish_chain())
    support, conflict = signal_engine.supporting_and_conflicting(decision)
    assert support
    assert isinstance(conflict, tuple)


def test_no_trade_returns_its_blocking_reasons_as_conflicts():
    decision = decide(bullish_technical(), wide_structure(), OptionMetrics())
    support, conflict = signal_engine.supporting_and_conflicting(decision)
    assert support == ()
    assert conflict == decision.blocking_reasons


# ------------------------------------------------------- duplicate suppression

def test_an_unchanged_setup_is_not_a_material_change():
    first = decide(bullish_technical(), wide_structure(), bullish_chain())
    second = decide(bullish_technical(), wide_structure(), bullish_chain())
    assert signal_engine.material_change(None, first, SETTINGS) is True
    assert signal_engine.material_change(first, second, SETTINGS) is False


def test_a_direction_change_is_material():
    call = decide(bullish_technical(), wide_structure(), bullish_chain())
    put = decide(bearish_technical(), wide_structure(MarketStructure.LH_LL), bearish_chain())
    assert signal_engine.material_change(call, put, SETTINGS) is True


def test_a_large_score_move_is_material():
    first = decide(bullish_technical(), wide_structure(), bullish_chain())
    # Real volume confirmation plus support arriving immediately underfoot.
    supportive = LevelSet(levels=(
        Level(24_880.0, "SUPPORT", "put OI concentration", 3.0, "heavy put OI"),
        Level(25_100.0, "RESISTANCE", "previous day high", 3.0, "prior session high"),
    ))
    stronger = decide(bullish_technical(relative_volume=3.0), wide_structure(),
                      bullish_chain(), levels=supportive)
    assert stronger.bullish_score - first.bullish_score >= 1.5
    assert signal_engine.material_change(first, stronger, SETTINGS) is True


def test_a_small_score_drift_is_not_material():
    """Noise must not re-trigger an alert every five minutes."""
    first = decide(bullish_technical(), wide_structure(), bullish_chain())
    drifted = decide(bullish_technical(relative_volume=3.0), wide_structure(),
                     bullish_chain())
    assert 0 < drifted.bullish_score - first.bullish_score < 1.5
    assert signal_engine.material_change(first, drifted, SETTINGS) is False
