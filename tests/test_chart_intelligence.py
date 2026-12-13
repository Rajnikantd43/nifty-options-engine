from datetime import datetime, timedelta

import pytest

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_intelligence import (
    ChartPatternEvent,
    DataQuality,
    EvidenceState,
    MarketStructureEvent,
    PriceLevel,
    build_confirmed_swings,
    configuration_fingerprint,
    evaluate_confluence,
)


START = datetime(2026, 10, 12, 9, 15, tzinfo=IST)


def make_bars(highs, lows=None):
    lows = lows or [value - 2 for value in highs]
    return [Candle("NSE_INDEX|Nifty 50", START + timedelta(minutes=5 * index), 5,
                   (high + low) / 2, high, low, (high + low) / 2,
                   closed=True)
            for index, (high, low) in enumerate(zip(highs, lows))]


def test_confirmed_swing_has_delayed_availability_and_no_future_leak():
    bars = make_bars([102, 103, 108, 104, 103, 105, 107])
    as_of = bars[4].start + timedelta(minutes=5)

    result = build_confirmed_swings(bars, source_data_id="fixture-v1", as_of=as_of,
                                    lookback=2)
    swing = next(event for event in result.events if event.event_type == "SWING_HIGH")

    assert swing.pivot_timestamp == bars[2].start
    assert swing.observation_timestamp == bars[2].start + timedelta(minutes=5)
    assert swing.confirmation_timestamp == as_of
    assert swing.earliest_available_timestamp == as_of
    assert not swing.available_at(as_of - timedelta(microseconds=1))
    assert swing.available_at(as_of)

    extended = build_confirmed_swings(bars, source_data_id="fixture-v1",
                                      as_of=bars[-1].start + timedelta(minutes=5),
                                      lookback=2)
    assert swing in extended.events


def test_patterns_cannot_be_confirmed_before_confirmation_time():
    fingerprint = configuration_fingerprint({"rule": "fixture"})
    confirmation = START + timedelta(minutes=15)
    pattern = ChartPatternEvent(
        instrument="NSE_INDEX|Nifty 50", timeframe="5m", source_data_id="fixture-v1",
        observation_timestamp=START + timedelta(minutes=10),
        confirmation_timestamp=confirmation, earliest_available_timestamp=confirmation,
        detector_name="fixture_pattern", detector_version="1",
        configuration_fingerprint=fingerprint, pattern="TEST_PATTERN",
    )

    assert not pattern.confirmed_at(confirmation - timedelta(microseconds=1))
    assert pattern.confirmed_at(confirmation)


def test_duplicate_or_out_of_order_candles_fail_closed():
    bars = make_bars([102, 103, 108, 104, 103])
    as_of = bars[-1].start + timedelta(minutes=5)

    duplicate = build_confirmed_swings([*bars, bars[-1]], source_data_id="fixture-v1",
                                       as_of=as_of)
    reversed_rows = build_confirmed_swings(list(reversed(bars)), source_data_id="fixture-v1",
                                           as_of=as_of)

    assert duplicate.data_quality is DataQuality.BLOCKED
    assert "duplicate" in duplicate.quality_notes[0]
    assert reversed_rows.data_quality is DataQuality.BLOCKED
    assert not duplicate.events and not reversed_rows.events


def test_gaps_split_pivot_windows_and_are_reported():
    bars = make_bars([102, 103, 108, 104, 103, 105])
    missing = bars.pop(3)
    as_of = bars[-1].start + timedelta(minutes=5)

    result = build_confirmed_swings(bars, source_data_id="fixture-v1", as_of=as_of,
                                    lookback=2)

    assert result.data_quality is DataQuality.INCOMPLETE
    assert result.quality_notes
    assert missing.start not in {event.pivot_timestamp for event in result.events}


def make_event(direction, earliest, label):
    fingerprint = configuration_fingerprint({"label": label})
    return MarketStructureEvent(
        instrument="NSE_INDEX|Nifty 50", timeframe="5m", source_data_id="fixture-v1",
        observation_timestamp=earliest, confirmation_timestamp=earliest,
        earliest_available_timestamp=earliest, detector_name=label,
        detector_version="1", configuration_fingerprint=fingerprint,
        direction=direction, event_type=label,
        price_levels=(PriceLevel("level", 100.0),),
    )


def test_confluence_is_explainable_and_never_invents_a_score():
    as_of = START + timedelta(hours=1)
    records = [make_event(1, START, "up_structure"),
               make_event(-1, START, "down_pattern"),
               make_event(1, as_of + timedelta(minutes=5), "future_event")]

    report = evaluate_confluence(records, focal_direction=1, as_of=as_of)

    assert report.state is EvidenceState.CONFLICTED
    assert report.supporting == ("up_structure",)
    assert report.opposing == ("down_pattern",)
    assert report.unavailable == ("future_event",)
    assert not hasattr(report, "score") and not hasattr(report, "probability")


def test_confluence_supports_neutral_and_insufficient_data_states():
    assert evaluate_confluence([], focal_direction=1, as_of=START).state is EvidenceState.INSUFFICIENT_DATA
    available = make_event(1, START, "up_structure")
    assert evaluate_confluence([available], focal_direction=None,
                               as_of=START).state is EvidenceState.NEUTRAL


def test_configuration_fingerprint_is_stable_and_configuration_bound():
    assert configuration_fingerprint({"a": 1, "b": 2}) == configuration_fingerprint({"b": 2, "a": 1})
    assert configuration_fingerprint({"a": 1}) != configuration_fingerprint({"a": 2})
    with pytest.raises(ValueError):
        configuration_fingerprint({"not_finite": float("nan")})


@pytest.mark.parametrize(("minutes", "expected_start", "expected_end"), [
    (15, (9, 15), (9, 30)),
    (30, (9, 15), (9, 45)),
    (60, (9, 15), (10, 15)),
])
def test_mtf_reuses_session_anchored_closed_buckets(minutes, expected_start, expected_end):
    from research.decision.mtf import closed_bars

    bars = make_bars([100 + index for index in range(12)])
    rows = [(bar.start, bar.open, bar.high, bar.low, bar.close) for bar in bars]
    as_of = START.replace(hour=expected_end[0], minute=expected_end[1])

    result, excluded = closed_bars(rows, as_of, minutes)

    assert result
    first = result[0]
    assert (first.start.hour, first.start.minute) == expected_start
    assert first.end == as_of
    assert first.minutes == minutes
    assert not excluded


def test_mtf_rejects_forming_and_missing_constituents_without_filling():
    from research.decision.mtf import closed_bars

    bars = make_bars([100 + index for index in range(6)])
    rows = [(bar.start, bar.open, bar.high, bar.low, bar.close) for bar in bars]
    rows.pop(2)

    closed, excluded = closed_bars(rows, START + timedelta(minutes=30), 15)

    assert excluded
    assert any(reason.startswith("MISSING_CONSTITUENTS") for _, reason in excluded)
    assert all(bar.start != START for bar in closed)
