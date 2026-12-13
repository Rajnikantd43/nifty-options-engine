"""Indicator, structure and level tests, including reference-value checks."""

import pytest

from app.config.settings import Settings, StrategyConfig
from app.indicators import levels as levels_module
from app.indicators import structure as structure_module
from app.indicators import technical
from app.market_data.models import (
    Candle, MarketStructure, OptionMetrics, StructureSnapshot, TechnicalSnapshot,
)

from tests.conftest import ist


CONFIG = StrategyConfig()


def bars(values, volumes=None, interval=5, start_minute=15):
    """Closed candles at `interval` spacing with the given closes."""
    result = []
    minute = start_minute
    hour = 9
    for index, close in enumerate(values):
        volume = 0 if volumes is None else volumes[index]
        result.append(Candle(
            instrument_key="NSE_INDEX|Nifty 50", start=ist(hour, minute),
            interval_minutes=interval, open=close, high=close + 1.0,
            low=close - 1.0, close=close, volume=volume,
            turnover=close * volume, closed=True,
        ))
        minute += interval
        while minute >= 60:
            minute -= 60
            hour += 1
    return result


# ------------------------------------------------------------------------- EMA

def test_ema_of_a_flat_series_is_the_level():
    assert technical.ema([100.0] * 30, 9) == pytest.approx(100.0)


def test_ema_matches_a_hand_computed_value():
    """EMA(3) seeded with the mean of the first 3 values, multiplier 2/(3+1)=0.5."""
    # seed = mean(1,2,3) = 2.0; then 4 -> (4-2)*0.5+2 = 3.0; then 5 -> (5-3)*0.5+3 = 4.0
    assert technical.ema([1.0, 2.0, 3.0, 4.0, 5.0], 3) == pytest.approx(4.0)


def test_ema_needs_at_least_period_values():
    assert technical.ema([1.0, 2.0], 9) is None
    assert technical.ema([], 9) is None


def test_ema_reacts_faster_than_a_longer_ema_on_a_rising_series():
    values = [float(index) for index in range(1, 61)]
    fast = technical.ema(values, 9)
    slow = technical.ema(values, 50)
    assert fast is not None and slow is not None and fast > slow


def test_ema_series_length_is_consistent():
    values = [float(index) for index in range(1, 21)]
    assert len(technical.ema_series(values, 5)) == len(values) - 5 + 1
    assert technical.ema_series(values, 5)[-1] == pytest.approx(technical.ema(values, 5))


# ------------------------------------------------------------------------- RSI

def test_rsi_of_a_monotonic_rise_is_one_hundred():
    assert technical.rsi([float(index) for index in range(1, 40)], 14) == pytest.approx(100.0)


def test_rsi_of_a_monotonic_fall_is_zero():
    assert technical.rsi([float(index) for index in range(40, 1, -1)], 14) == pytest.approx(0.0)


def test_rsi_of_a_flat_series_is_neutral():
    assert technical.rsi([100.0] * 40, 14) == pytest.approx(50.0)


def test_rsi_of_a_symmetric_zigzag_is_near_fifty():
    values = [100.0 + (2.0 if index % 2 else 0.0) for index in range(60)]
    value = technical.rsi(values, 14)
    assert value is not None and 45.0 <= value <= 55.0


def test_rsi_needs_more_than_period_values():
    assert technical.rsi([1.0] * 14, 14) is None
    assert technical.rsi([1.0] * 15, 14) is not None


# ------------------------------------------------------------------------ MACD

def test_macd_is_positive_in_an_uptrend_and_negative_in_a_downtrend():
    rising = [float(index) for index in range(1, 80)]
    macd_value, signal, histogram = technical.macd(rising, 12, 26, 9)
    assert macd_value is not None and macd_value > 0
    assert signal is not None and histogram is not None

    falling = list(reversed(rising))
    macd_down, _, _ = technical.macd(falling, 12, 26, 9)
    assert macd_down is not None and macd_down < 0


def test_macd_of_a_flat_series_is_zero():
    macd_value, signal, histogram = technical.macd([50.0] * 80, 12, 26, 9)
    assert macd_value == pytest.approx(0.0)
    assert signal == pytest.approx(0.0)
    assert histogram == pytest.approx(0.0)


def test_macd_line_appears_before_its_signal_line():
    """Reporting MACD without a signal during warm-up is correct, not a bug."""
    values = [float(index) for index in range(1, 30)]
    macd_value, signal, histogram = technical.macd(values, 12, 26, 9)
    assert macd_value is not None
    assert signal is None and histogram is None


def test_macd_is_unavailable_below_the_slow_period():
    assert technical.macd([1.0] * 20, 12, 26, 9) == (None, None, None)


# ------------------------------------------------------------------------- ATR

def test_atr_of_constant_range_bars_equals_that_range():
    candles = [Candle("K", ist(9, 15 + index), 1, 100.0, 110.0, 100.0, 105.0, closed=True)
               for index in range(40)]
    # Each bar: high-low = 10, |high-prevclose| = 5, |low-prevclose| = 5 -> TR = 10.
    assert technical.atr(candles, 14) == pytest.approx(10.0)


def test_atr_accounts_for_gaps_through_the_previous_close():
    candles = [Candle("K", ist(9, 15), 1, 100.0, 101.0, 99.0, 100.0, closed=True),
               Candle("K", ist(9, 16), 1, 120.0, 121.0, 119.0, 120.0, closed=True)]
    # Gap up: |121 - 100| = 21 dominates the 2-point bar range.
    assert technical.true_ranges(candles) == [pytest.approx(21.0)]


def test_atr_needs_period_true_ranges():
    candles = [Candle("K", ist(9, 15 + index), 1, 100.0, 101.0, 99.0, 100.0, closed=True)
               for index in range(10)]
    assert technical.atr(candles, 14) is None


def test_true_ranges_of_a_single_bar_is_empty():
    assert technical.true_ranges([Candle("K", ist(9, 15), 1, 1, 2, 0.5, 1)]) == []


# ------------------------------------------------------------------------ VWAP

def test_vwap_is_volume_weighted_when_volume_exists():
    candles = [
        Candle("K", ist(9, 15), 5, 100, 102, 98, 100, volume=100, closed=True),
        Candle("K", ist(9, 20), 5, 100, 202, 198, 200, volume=300, closed=True),
    ]
    # Typical prices 100 and 200, weights 100 and 300 -> (100*100+200*300)/400 = 175.
    result = technical.vwap(candles)
    assert result.volume_weighted is True
    assert result.value == pytest.approx(175.0)


def test_vwap_falls_back_to_mean_typical_price_for_an_index():
    """NIFTY 50 is an index: it reports no volume, so this path is the live one."""
    candles = [
        Candle("K", ist(9, 15), 5, 100, 102, 98, 100, volume=0, closed=True),
        Candle("K", ist(9, 20), 5, 100, 202, 198, 200, volume=0, closed=True),
    ]
    result = technical.vwap(candles)
    assert result.volume_weighted is False
    assert result.value == pytest.approx(150.0)


def test_vwap_of_nothing_is_none():
    assert technical.vwap([]).value is None


def test_relative_volume_is_none_without_real_volume():
    assert technical.relative_volume(bars([100.0] * 30), 20) is None


def test_relative_volume_compares_against_the_recent_mean():
    volumes = [100] * 20 + [300]
    candles = bars([100.0] * 21, volumes)
    assert technical.relative_volume(candles, 20) == pytest.approx(3.0)


def test_relative_volume_needs_enough_history():
    assert technical.relative_volume(bars([100.0] * 5, [10] * 5), 20) is None


# --------------------------------------------------------------- session levels

def test_opening_range_is_withheld_until_the_window_is_complete():
    two_bars = bars([100.0, 101.0])            # 09:15 and 09:20 -> 10 minutes
    assert technical.opening_range(two_bars, ist(9, 15).date(), 15) == (None, None)

    three_bars = bars([100.0, 101.0, 102.0])   # covers 09:15-09:29
    high, low = technical.opening_range(three_bars, ist(9, 15).date(), 15)
    assert high == pytest.approx(103.0) and low == pytest.approx(99.0)


def test_previous_day_levels_use_the_prior_session_only():
    from datetime import date
    yesterday = bars([100.0, 110.0])
    for candle in yesterday:
        candle.start = candle.start.replace(day=25)
    today = bars([120.0, 130.0])
    high, low, close = technical.previous_day_levels(
        yesterday + today, date(2026, 9, 28))
    assert high == pytest.approx(111.0)
    assert low == pytest.approx(99.0)
    assert close == pytest.approx(110.0)


def test_previous_day_levels_absent_on_the_first_session():
    assert technical.previous_day_levels(bars([100.0]), ist(9, 15).date()) == (None, None, None)


# ------------------------------------------------------------ warm-up gating

def test_indicators_are_not_ready_without_enough_history():
    snapshot = technical.compute(bars([100.0] * 10), CONFIG)
    assert snapshot.ready is False
    assert snapshot.missing
    assert any("warm-up" in item or "EMA" in item for item in snapshot.missing)


def test_indicators_become_ready_with_enough_history(rising_candles):
    snapshot = technical.compute(rising_candles, CONFIG)
    assert snapshot.ready is True, snapshot.missing
    assert snapshot.missing == ()
    assert snapshot.ema_fast is not None and snapshot.ema_slow is not None
    assert snapshot.rsi is not None and snapshot.atr is not None
    assert snapshot.macd_signal is not None


def test_compute_ignores_forming_candles(rising_candles):
    """A forming bar must not influence any indicator."""
    ready = technical.compute(rising_candles, CONFIG)
    polluted = list(rising_candles) + [Candle(
        "NSE_INDEX|Nifty 50", ist(15, 25), 5, 99_000, 99_500, 98_000, 99_000,
        closed=False)]
    assert technical.compute(polluted, CONFIG).ema_fast == pytest.approx(ready.ema_fast)


def test_compute_with_no_candles_is_safe():
    snapshot = technical.compute([], CONFIG)
    assert snapshot.ready is False and snapshot.candles_used == 0


def test_ema_alignment_is_bullish_in_an_uptrend(rising_candles):
    snapshot = technical.compute(rising_candles, CONFIG)
    assert snapshot.ema_fast > snapshot.ema_mid > snapshot.ema_slow


def test_ema_alignment_is_bearish_in_a_downtrend(falling_candles):
    snapshot = technical.compute(falling_candles, CONFIG)
    assert snapshot.ema_fast < snapshot.ema_mid < snapshot.ema_slow


def test_warmup_requirement_scales_with_the_slowest_indicator():
    assert StrategyConfig().warmup_candles_needed() >= 100
    assert StrategyConfig(ema_slow=200).warmup_candles_needed() >= 400


# -------------------------------------------------------------------- structure

def test_swing_detection_finds_a_clean_pivot():
    candles = bars([100.0, 105.0, 110.0, 105.0, 100.0])
    highs, lows = structure_module.find_swings(candles, lookback=2)
    assert len(highs) == 1
    assert highs[0].price == pytest.approx(111.0)


def test_swing_detection_requires_bars_on_both_sides():
    """A pivot is never confirmed using bars that have not closed yet."""
    candles = bars([100.0, 105.0, 110.0])
    assert structure_module.find_swings(candles, lookback=2) == ([], [])


def test_swing_minimum_distance_suppresses_noise():
    noisy = bars([100.0, 100.2, 100.4, 100.2, 100.0, 100.3, 100.5, 100.3, 100.1])
    unfiltered, _ = structure_module.find_swings(noisy, lookback=2, min_distance=0.0)
    filtered, _ = structure_module.find_swings(noisy, lookback=2, min_distance=5.0)
    assert len(unfiltered) > len(filtered)


# A trend with genuine pullbacks. A monotonic staircase deliberately does NOT
# appear here: every bar in one would be exceeded by a later bar, so no pivot is
# ever confirmable and UNCLEAR is the correct answer for it.
UPTREND_CLOSES = [100.0, 105.0, 120.0, 112.0, 108.0, 115.0, 125.0, 135.0,
                  128.0, 122.0, 130.0, 140.0, 150.0, 143.0, 138.0, 145.0,
                  155.0, 165.0, 158.0, 152.0]


def test_uptrend_is_classified_as_higher_highs_and_higher_lows():
    snapshot = structure_module.classify(bars(UPTREND_CLOSES), CONFIG, atr=3.0)
    assert snapshot.structure is MarketStructure.HH_HL
    assert structure_module.is_bullish(snapshot.structure)
    assert len(snapshot.swing_highs) >= 3 and len(snapshot.swing_lows) >= 3
    highs = [swing.price for swing in snapshot.swing_highs]
    lows = [swing.price for swing in snapshot.swing_lows]
    assert highs == sorted(highs)
    assert lows == sorted(lows)


def test_downtrend_is_classified_as_lower_highs_and_lower_lows():
    mirrored = [400.0 - close for close in UPTREND_CLOSES]
    snapshot = structure_module.classify(bars(mirrored), CONFIG, atr=3.0)
    assert snapshot.structure is MarketStructure.LH_LL
    assert structure_module.is_bearish(snapshot.structure)


def test_a_monotonic_staircase_has_no_confirmable_swings():
    """Documents the pivot rule: a bar exceeded later is not a swing high."""
    snapshot = structure_module.classify(
        bars([100.0 + index * 5 for index in range(30)]), CONFIG, atr=3.0)
    assert snapshot.swing_highs == ()
    assert snapshot.structure is MarketStructure.UNCLEAR


def test_healthy_uptrend_is_not_reported_as_a_failed_breakdown():
    """Regression: comparing the window low against the newest swing low
    flagged a failed breakout on every clean trend."""
    snapshot = structure_module.classify(bars(UPTREND_CLOSES), CONFIG, atr=3.0)
    assert snapshot.failed_breakout is False


def test_tight_sideways_price_is_a_range_not_a_trend():
    closes = [100.0 + (index % 4) * 0.5 for index in range(40)]
    snapshot = structure_module.classify(bars(closes), CONFIG, atr=20.0)
    assert snapshot.structure is MarketStructure.RANGE
    assert snapshot.consolidating is True
    assert not structure_module.is_bullish(snapshot.structure)


def test_structure_is_unclear_with_too_few_candles():
    snapshot = structure_module.classify(bars([100.0, 101.0]), CONFIG, atr=2.0)
    assert snapshot.structure is MarketStructure.UNCLEAR
    assert snapshot.evidence


def test_structure_records_evidence_for_every_classification():
    closes = [100.0 + index for index in range(40)]
    snapshot = structure_module.classify(bars(closes), CONFIG, atr=2.0)
    assert snapshot.evidence
    assert snapshot.range_high is not None and snapshot.range_low is not None


def test_failed_breakout_is_detected():
    """A confirmed swing high is exceeded intrabar, then price closes below it."""
    candles = bars([100.0, 105.0, 120.0, 108.0, 104.0, 110.0, 112.0])
    candles[-1].high = 130.0          # spikes above the 121 swing high
    candles[-1].close = 112.0         # but closes back below it
    snapshot = structure_module.classify(candles, CONFIG, atr=2.0)
    assert snapshot.last_swing_high == pytest.approx(121.0)
    assert snapshot.failed_breakout is True
    assert any("closed back below" in item for item in snapshot.evidence)


# ----------------------------------------------------------------------- levels

def level_inputs(spot=24_900.0):
    settings = Settings()
    tech = TechnicalSnapshot(
        atr=40.0, day_high=24_950.0, day_low=24_820.0,
        previous_day_high=25_000.0, previous_day_low=24_750.0,
        previous_day_close=24_880.0,
        opening_range_high=24_930.0, opening_range_low=24_860.0,
    )
    metrics = OptionMetrics(call_resistance=25_000.0, put_support=24_800.0,
                            max_call_oi_addition_strike=24_950.0,
                            max_put_oi_addition_strike=24_850.0)
    return spot, tech, StructureSnapshot(), metrics, settings


def test_levels_are_classified_relative_to_spot():
    spot, tech, struct, metrics, settings = level_inputs()
    result = levels_module.build(spot, tech, struct, metrics, settings)
    assert result.levels
    for level in result.levels:
        if level.kind == "SUPPORT":
            assert level.price < spot
        else:
            assert level.price > spot


def test_nearest_support_and_resistance_are_the_closest_ones():
    spot, tech, struct, metrics, settings = level_inputs()
    result = levels_module.build(spot, tech, struct, metrics, settings)
    support = result.nearest_support(spot)
    resistance = result.nearest_resistance(spot)
    assert support is not None and resistance is not None
    assert support.price < spot < resistance.price
    for level in result.supports_below(spot):
        assert level.price <= support.price
    for level in result.resistances_above(spot):
        assert level.price >= resistance.price


def test_every_level_carries_its_provenance():
    spot, tech, struct, metrics, settings = level_inputs()
    for level in levels_module.build(spot, tech, struct, metrics, settings).levels:
        assert level.source and level.evidence
        assert level.weight > 0


def test_confluent_levels_merge_and_gain_weight():
    """Previous-day high at 25000 coincides with the heaviest call OI strike."""
    spot, tech, struct, metrics, settings = level_inputs()
    result = levels_module.build(spot, tech, struct, metrics, settings)
    at_25000 = [level for level in result.levels if abs(level.price - 25_000.0) < 10]
    assert len(at_25000) == 1
    assert at_25000[0].weight > levels_module.WEIGHT_PREVIOUS_DAY
    assert "+" in at_25000[0].source


def test_levels_are_produced_without_an_option_chain():
    spot, tech, struct, _, settings = level_inputs()
    result = levels_module.build(spot, tech, struct, OptionMetrics(), settings)
    assert result.levels
    assert all("OI" not in level.source for level in result.levels)


def test_no_levels_without_any_inputs():
    result = levels_module.build(24_900.0, TechnicalSnapshot(), StructureSnapshot(),
                                 OptionMetrics(), Settings())
    assert result.levels == ()
    assert result.nearest_support(24_900.0) is None
    assert result.nearest_resistance(24_900.0) is None
