from datetime import datetime, timedelta

import pytest

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_event_export import (
    PreregisteredBarrier,
    VerifiedOptionQuotePair,
    export_chart_event_outcomes,
)
from research.chart_research_adapter import ResearchChartEvent


START = datetime(2026, 10, 8, 9, 15, tzinfo=IST)
KEY = "NSE_INDEX|Nifty 50"


def bars(closes):
    output = []
    previous = closes[0]
    for index, close in enumerate(closes):
        start = START + timedelta(minutes=5 * index)
        output.append(Candle(KEY, start, 5, previous, max(previous, close) + 2,
                             min(previous, close) - 2, close, closed=True))
        previous = close
    return output


def event(available_at, direction=1):
    return ResearchChartEvent(
        snapshot_id="snapshot-a", event_id="event-a", feature_version="structure-patterns/1.0.0",
        instrument=KEY, timeframe="5m", origin_timestamp=available_at - timedelta(minutes=10),
        confirmation_timestamp=available_at, availability_timestamp=available_at,
        category="MARKET_STRUCTURE", event_type="BOS", direction=direction,
        regime_context="TRENDING_UP",
        anchors=(), invalidation_rule=("close back across level",), quality_flags=(),
        evidence_provenance=(("source_data_id", "fixture"),),
    )


def test_outcome_export_requires_exact_future_bars_and_keeps_features_separate():
    candles = bars([100, 101, 102, 108, 105])
    observed = event(candles[1].start + timedelta(minutes=5))
    barrier = PreregisteredBarrier(111, 90, "registered-test-1")

    outcomes = export_chart_event_outcomes([observed], candles, horizons_minutes=(10,),
                                           barriers={observed.event_id: barrier})
    outcome = outcomes[0]

    assert outcome.outcome_status == "COMPLETE"
    assert outcome.future_close == candles[3].close
    assert outcome.underlying_close_move == pytest.approx(candles[3].close - candles[1].close)
    assert outcome.maximum_favorable_excursion > 0
    assert outcome.maximum_adverse_excursion <= 0
    assert outcome.target_before_stop == "NEITHER_BY_HORIZON"
    assert outcome.feature_fingerprint
    assert outcome.option_coverage_status == "UNAVAILABLE"
    assert outcome.regime_context == "TRENDING_UP"


def test_missing_future_bar_is_incomplete_never_interpolated():
    candles = bars([100, 101, 102, 108, 105])
    observed = event(candles[1].start + timedelta(minutes=5))
    incomplete = candles[:3] + candles[4:]

    outcome = export_chart_event_outcomes([observed], incomplete,
                                          horizons_minutes=(10,))[0]

    assert outcome.outcome_status == "INCOMPLETE_PATH"
    assert outcome.future_close is None
    assert outcome.underlying_close_move is None


def test_short_event_excursions_use_favorable_down_and_adverse_up():
    candles = bars([100, 101, 98, 103])
    observed = event(candles[1].start + timedelta(minutes=5), direction=-1)

    outcome = export_chart_event_outcomes([observed], candles,
                                          horizons_minutes=(10,))[0]

    assert outcome.maximum_favorable_excursion > 0
    assert outcome.maximum_adverse_excursion < 0


def test_barrier_tie_is_stop_first_and_requires_explicit_levels():
    candles = bars([100, 101, 100, 100])
    candles[2].high, candles[2].low = 112, 88
    observed = event(candles[1].start + timedelta(minutes=5))

    outcome = export_chart_event_outcomes(
        [observed], candles, horizons_minutes=(5,),
        barriers={observed.event_id: PreregisteredBarrier(110, 90, "registered-2")},
    )[0]

    assert outcome.target_before_stop == "STOP_FIRST_SAME_BAR"
    with pytest.raises(ValueError, match="long barrier"):
        export_chart_event_outcomes(
            [observed], candles, horizons_minutes=(5,),
            barriers={observed.event_id: PreregisteredBarrier(90, 110, "bad-levels")},
        )


def test_option_outcome_requires_explicit_fresh_executable_quote_pair():
    candles = bars([100, 101, 102, 103, 104])
    observed = event(candles[1].start + timedelta(minutes=5))
    pair = VerifiedOptionQuotePair(
        event_id=observed.event_id, horizon_minutes=10, instrument_key="NSE_FO|NIFTY_CE",
        entry_timestamp=observed.availability_timestamp, entry_ask=50.0, entry_age_seconds=1,
        exit_timestamp=observed.availability_timestamp + timedelta(minutes=10),
        exit_bid=55.0, exit_age_seconds=2, max_quote_age_seconds=30,
        coverage_status="EXECUTABLE", quote_source_id="quote-fixture",
    )

    outcome = export_chart_event_outcomes([observed], candles, horizons_minutes=(10,),
                                          option_quotes=(pair,))[0]

    assert outcome.option_coverage_status == "EXECUTABLE_QUOTES_GROSS_ONLY"
    assert outcome.option_gross_premium_change == 5.0
    assert outcome.option_quote_source_id == "quote-fixture"

    stale = VerifiedOptionQuotePair(**{**pair.__dict__, "exit_age_seconds": 999})
    rejected = export_chart_event_outcomes([observed], candles, horizons_minutes=(10,),
                                           option_quotes=(stale,))[0]
    assert rejected.option_coverage_status == "REJECTED_QUOTE_PAIR"
