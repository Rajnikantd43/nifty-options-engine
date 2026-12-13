from datetime import datetime, timedelta

import pytest

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_intelligence import (
    DataQuality,
    MarketStructureEvent,
    PriceLevel,
    SwingBuildResult,
    build_confirmed_swings,
)
from research.chart_phase2 import (
    DetectorConfig,
    analyze_chart,
    automatic_drawings,
    detect_structure_events,
    timeframe_availability,
)
from research.chart_phase2_render import select_chart_overlays


START = datetime(2026, 10, 12, 9, 15, tzinfo=IST)
KEY = "NSE_INDEX|Nifty 50"


def bars(highs, lows=None, *, start=START):
    lows = lows or [high - 2 for high in highs]
    return [Candle(KEY, start + timedelta(minutes=index * 5), 5,
                   (high + low) / 2, high, low, (high + low) / 2, closed=True)
            for index, (high, low) in enumerate(zip(highs, lows))]


def result_for(rows, config, as_of=None):
    as_of = as_of or rows[-1].start + timedelta(minutes=5)
    swings = build_confirmed_swings(rows, source_data_id="phase2-fixture", as_of=as_of,
                                    lookback=1)
    return detect_structure_events(rows, swings, source_data_id="phase2-fixture",
                                   as_of=as_of, config=config)


def confirmed_pivots(rows, pivots, as_of=None):
    as_of = as_of or rows[-1].start + timedelta(minutes=5)
    events = []
    for index, kind, price in pivots:
        pivot_time = rows[index].start
        available = rows[index + 2].start + timedelta(minutes=5)
        events.append(MarketStructureEvent(
            instrument=KEY, timeframe="5m", source_data_id="phase2-fixture",
            observation_timestamp=pivot_time + timedelta(minutes=5),
            confirmation_timestamp=available, earliest_available_timestamp=available,
            detector_name="confirmed_swing_adapter", detector_version="1.0.0",
            configuration_fingerprint="a" * 64,
            price_levels=(PriceLevel(kind, price),),
            event_type="SWING_HIGH" if kind == "high" else "SWING_LOW",
            pivot_timestamp=pivot_time,
        ))
    return SwingBuildResult(tuple(events), DataQuality.GOOD, (), as_of)


def test_compression_requires_a_smaller_complete_range():
    rows = bars([110, 109, 111, 103, 102, 104, 108, 107, 109],
                [90, 89, 91, 101, 100, 102, 106, 105, 107])
    config = DetectorConfig(range_bars=3, compression_ratio=0.5)

    events = result_for(rows, config)

    assert sum(getattr(event, "event_type", "") == "RANGE_COMPRESSION" for event in events) == 1


def test_expansion_and_breakout_require_closed_breaking_candle():
    highs = [100.5] * 14 + [110, 109, 111, 103, 102, 104, 115]
    lows = [98.5] * 14 + [90, 89, 91, 101, 100, 102, 102]
    rows = bars(highs, lows)
    config = DetectorConfig(range_bars=3, compression_ratio=0.5,
                            expansion_multiple=1.1)
    as_of = rows[-1].start + timedelta(minutes=5)

    events = result_for(rows, config, as_of)

    assert any(getattr(event, "event_type", "") == "RANGE_EXPANSION" for event in events)
    earlier = result_for(rows, config, rows[-1].start)
    assert not any(getattr(event, "event_type", "") == "RANGE_EXPANSION" for event in earlier)


def test_gap_blocks_range_windows_and_marks_swing_quality_incomplete():
    rows = bars([110, 109, 111, 103, 102, 104, 108, 107, 109])
    rows.pop(4)
    config = DetectorConfig(range_bars=3, compression_ratio=0.5)

    swings = build_confirmed_swings(rows, source_data_id="phase2-fixture",
                                    as_of=rows[-1].start + timedelta(minutes=5), lookback=1)
    events = detect_structure_events(rows, swings, source_data_id="phase2-fixture",
                                      as_of=rows[-1].start + timedelta(minutes=5), config=config)

    assert swings.data_quality is DataQuality.INCOMPLETE
    assert not any(getattr(event, "event_type", "") == "RANGE_COMPRESSION" for event in events)


def test_mtf_reports_complete_and_unavailable_timeframes_at_exact_close():
    rows = bars([100 + index for index in range(12)])
    as_of = START + timedelta(minutes=15)

    availability = timeframe_availability(rows, as_of=as_of)

    assert availability[15] == ("COMPLETE", 1)
    assert availability[30] == ("FORMING", 0)
    assert availability[60] == ("FORMING", 0)


def test_mtf_blocks_duplicate_and_out_of_order_bars():
    rows = bars([100 + index for index in range(6)])
    duplicate = timeframe_availability([*rows, rows[-1]],
                                       as_of=START + timedelta(minutes=30))
    out_of_order = timeframe_availability(list(reversed(rows)),
                                          as_of=START + timedelta(minutes=30))

    assert all(state == "BLOCKED_DUPLICATE_OR_UNORDERED" for state, _ in duplicate.values())
    assert all(state == "BLOCKED_DUPLICATE_OR_UNORDERED" for state, _ in out_of_order.values())


def test_future_duplicate_candle_cannot_change_past_mtf_status():
    rows = bars([100 + index for index in range(6)])
    as_of = START + timedelta(minutes=15)

    before = timeframe_availability(rows, as_of=as_of)
    with_future_duplicate = timeframe_availability([*rows, rows[-1]], as_of=as_of)

    assert before == with_future_duplicate


def test_detected_events_are_reproducible_and_do_not_read_beyond_asof():
    rows = bars([100, 101, 105, 102, 100, 103, 106, 101, 99, 102, 107, 105, 108])
    config = DetectorConfig(range_bars=3)
    as_of = rows[8].start + timedelta(minutes=5)

    first = result_for(rows[:9], config, as_of)
    later = result_for(rows, config, as_of)

    assert first == later
    assert all(event.earliest_available_timestamp <= as_of for event in first)


def test_detector_config_rejects_unbounded_or_invalid_values():
    with pytest.raises(ValueError):
        DetectorConfig(equal_tolerance=0)
    with pytest.raises(ValueError):
        DetectorConfig(compression_ratio=1.0)


def test_double_top_candidate_confirms_only_on_later_neckline_close():
    rows = bars([101, 102, 100, 101, 99, 100, 101, 102, 100, 101, 100, 99, 88, 90])
    swings = confirmed_pivots(rows, [(2, "high", 110), (6, "low", 90), (10, "high", 111)])
    config = DetectorConfig(equal_tolerance=3, min_separation_bars=5, range_bars=3)

    events = detect_structure_events(rows, swings, source_data_id="phase2-fixture",
                                     as_of=rows[-1].start + timedelta(minutes=5), config=config)

    patterns = [event.pattern for event in events if hasattr(event, "pattern")]
    assert "DOUBLE_TOP_CANDIDATE" in patterns
    assert "DOUBLE_TOP_CONFIRMED" in patterns
    confirmed = next(event for event in events if getattr(event, "pattern", "") == "DOUBLE_TOP_CONFIRMED")
    assert confirmed.confirmation_timestamp == rows[12].start + timedelta(minutes=5)


def test_nonmatching_extremes_do_not_form_double_top():
    rows = bars([101 + index % 3 for index in range(14)])
    swings = confirmed_pivots(rows, [(2, "high", 110), (6, "low", 90), (10, "high", 120)])
    config = DetectorConfig(equal_tolerance=3, min_separation_bars=5, range_bars=3)

    events = detect_structure_events(rows, swings, source_data_id="phase2-fixture",
                                     as_of=rows[-1].start + timedelta(minutes=5), config=config)

    assert not any(getattr(event, "pattern", "").startswith("DOUBLE_TOP") for event in events)


def test_higher_and_lower_swing_labels_use_correct_comparison_direction():
    rows = bars([100 + index % 3 for index in range(20)])
    swings = confirmed_pivots(rows, [(1, "high", 110), (3, "low", 90),
                                     (5, "high", 115), (7, "low", 95),
                                     (9, "high", 108), (11, "low", 85)])
    events = detect_structure_events(rows, swings, source_data_id="phase2-fixture",
                                     as_of=rows[-1].start + timedelta(minutes=5),
                                     config=DetectorConfig(range_bars=3, equal_tolerance=2))
    labels = {event.event_type for event in events if isinstance(event, MarketStructureEvent)}

    assert "HIGHER_HIGH" in labels
    assert "HIGHER_LOW" in labels
    assert "LOWER_HIGH" in labels
    assert "LOWER_LOW" in labels


def test_bos_and_choch_require_close_crossing_confirmed_structure_levels():
    highs = [100, 101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 120, 121, 119]
    lows = [90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100, 101, 109, 110, 95]
    rows = bars(highs, lows)
    rows[12].high, rows[12].close = 124, 122
    rows[13].close = 121
    rows[14].low, rows[14].close = 90, 95
    swings = confirmed_pivots(rows, [(1, "high", 110), (3, "low", 90),
                                     (5, "high", 115), (7, "low", 95),
                                     (9, "high", 120), (11, "low", 100)])
    events = detect_structure_events(rows, swings, source_data_id="phase2-fixture",
                                     as_of=rows[-1].start + timedelta(minutes=5),
                                     config=DetectorConfig(equal_tolerance=2, range_bars=3))
    labels = [event.event_type for event in events if isinstance(event, MarketStructureEvent)]

    assert "BOS" in labels
    assert "CHOCH" in labels


def test_automatic_drawings_keep_source_id_and_confirmed_anchors():
    rows = bars([100, 101, 106, 102, 100, 103, 107, 102, 99, 103, 108, 104, 109])
    as_of = rows[-1].start + timedelta(minutes=5)
    swings = build_confirmed_swings(rows, source_data_id="fixed-source", as_of=as_of,
                                    lookback=1)

    drawings = automatic_drawings(rows, source_data_id="fixed-source", as_of=as_of,
                                  swing_result=swings,
                                  config=DetectorConfig(range_bars=3))
    repeated = automatic_drawings(rows, source_data_id="fixed-source", as_of=as_of,
                                  swing_result=swings,
                                  config=DetectorConfig(range_bars=3))

    assert drawings == repeated
    assert all(item.source_data_id == "fixed-source" for item in drawings)
    assert all(item.confirmation_timestamp <= as_of for item in drawings)
    assert all(anchor.timestamp <= as_of for item in drawings for anchor in item.anchors)
    assert all({name for name, _ in item.higher_timeframe_availability} == {"15m", "30m", "60m"}
               for item in drawings if item.detector_name in {"range_state", "range_breakout"})


def test_chart_overlay_selection_is_layer_independent_and_bounded():
    rows = bars([100 + index % 3 for index in range(20)])
    as_of = rows[-1].start + timedelta(minutes=5)
    swings = confirmed_pivots(rows, [(1, "high", 110), (3, "low", 90),
                                     (5, "high", 115), (7, "low", 95),
                                     (9, "high", 120), (11, "low", 100)])
    overlays = automatic_drawings(rows, source_data_id="phase2-fixture", as_of=as_of,
                                  swing_result=swings)
    structure = select_chart_overlays(overlays, frozenset({"structure"}))
    all_layers = select_chart_overlays(overlays)

    assert all(item.overlay_type == "structure" for item in structure)
    assert len(all_layers) <= 12


def test_triangle_requires_monotone_converging_confirmed_swings():
    rows = bars([100 + index % 4 for index in range(18)])
    pivots = [(2, "high", 120), (4, "low", 90), (6, "high", 115),
              (8, "low", 95), (10, "high", 110), (12, "low", 100)]
    config = DetectorConfig(equal_tolerance=2, range_bars=3)
    positive = detect_structure_events(rows, confirmed_pivots(rows, pivots),
                                        source_data_id="phase2-fixture",
                                        as_of=rows[-1].start + timedelta(minutes=5), config=config)
    negative_pivots = [(2, "high", 120), (4, "low", 90), (6, "high", 115),
                       (8, "low", 85), (10, "high", 110), (12, "low", 80)]
    negative = detect_structure_events(rows, confirmed_pivots(rows, negative_pivots),
                                        source_data_id="phase2-fixture",
                                        as_of=rows[-1].start + timedelta(minutes=5), config=config)

    assert any(getattr(event, "pattern", "") == "TRIANGLE_CANDIDATE" for event in positive)
    assert not any(getattr(event, "pattern", "") == "TRIANGLE_CANDIDATE" for event in negative)


def test_bull_flag_candidate_confirms_on_later_close_above_frozen_flag():
    data = [(100, 102, 98, 100) for _ in range(15)]
    for index in range(6):
        opening = 100 + index * 4
        data.append((opening, opening + 5, opening - 1, opening + 4))
    for index in range(10):
        high = 126 - index
        low = high - 2
        data.append((low + 1, high, low, high - 1))
    data.append((126, 129, 125, 128))
    rows = [Candle(KEY, START + timedelta(minutes=index * 5), 5, *ohlc, closed=True)
            for index, ohlc in enumerate(data)]
    events = result_for(rows, DetectorConfig(range_bars=3))
    patterns = [event.pattern for event in events if hasattr(event, "pattern")]

    assert "BULL_FLAG_CANDIDATE" in patterns
    assert "BULL_FLAG_CONFIRMED" in patterns


def test_bear_flag_negative_fixture_does_not_emit_bull_flag():
    data = [(100, 102, 98, 100) for _ in range(15)]
    for index in range(6):
        opening = 124 - index * 4
        data.append((opening, opening + 1, opening - 5, opening - 4))
    for index in range(10):
        low = 100 + index
        high = low + 2
        data.append((high - 1, high, low, low + 1))
    rows = [Candle(KEY, START + timedelta(minutes=index * 5), 5, *ohlc, closed=True)
            for index, ohlc in enumerate(data)]
    events = result_for(rows, DetectorConfig(range_bars=3))

    assert any(getattr(event, "pattern", "") == "BEAR_FLAG_CANDIDATE" for event in events)
    assert not any(getattr(event, "pattern", "") == "BULL_FLAG_CANDIDATE" for event in events)


def test_double_top_cannot_use_pivots_from_different_sessions():
    first = bars([101 + index % 3 for index in range(8)])
    second_start = datetime(2026, 10, 13, 9, 15, tzinfo=IST)
    second = bars([101 + index % 3 for index in range(8)], start=second_start)
    rows = first + second
    pivots = [(2, "high", 110), (4, "low", 90), (10, "high", 111)]
    events = detect_structure_events(rows, confirmed_pivots(rows, pivots),
                                     source_data_id="phase2-fixture",
                                     as_of=rows[-1].start + timedelta(minutes=5),
                                     config=DetectorConfig(equal_tolerance=3,
                                                           min_separation_bars=2,
                                                           range_bars=3))

    assert not any(getattr(event, "pattern", "").startswith("DOUBLE_TOP") for event in events)
