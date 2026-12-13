"""Candle construction, 5-minute alignment, and look-ahead prevention."""

import pytest

from app.market_data.candle_builder import CandleBuilder, candles_from_rows, resample
from app.market_data.models import Tick
from app.utils.time_utils import (
    TimeError, floor_to_interval, next_boundary, candle_close_time,
)

from tests.conftest import ist


KEY = "NSE_INDEX|Nifty 50"


def tick(price: float, hour: int, minute: int, second: int = 0,
         volume: int | None = None, key: str = KEY) -> Tick:
    return Tick(instrument_key=key, timestamp=ist(hour, minute, second),
                last_price=price, volume_today=volume)


# ----------------------------------------------------------- interval alignment

@pytest.mark.parametrize("minute,expected", [
    (15, 15), (16, 15), (19, 15), (20, 20), (24, 20), (25, 25), (0, 0), (59, 55),
])
def test_five_minute_buckets_anchor_to_the_hour(minute, expected):
    assert floor_to_interval(ist(9, minute, 30), 5).minute == expected


def test_boundaries_do_not_drift_with_process_start_time():
    """The reason the scheduler must not use sleep(300)."""
    odd = ist(9, 17, 43)
    assert next_boundary(odd, 5) == ist(9, 20)
    assert next_boundary(ist(9, 20, 0), 5) == ist(9, 25)


def test_candle_close_time_is_the_end_of_the_interval():
    assert candle_close_time(ist(9, 15), 5) == ist(9, 20)


def test_naive_datetimes_are_refused():
    from datetime import datetime
    with pytest.raises(TimeError):
        floor_to_interval(datetime(2026, 9, 28, 9, 20), 5)


@pytest.mark.parametrize("minutes", [0, -5, 7, 11, 13])
def test_intervals_must_divide_an_hour(minutes):
    with pytest.raises(TimeError):
        floor_to_interval(ist(9, 20), minutes)


# ------------------------------------------------------------------- building

def test_builds_ohlc_from_ticks_in_one_bucket():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    for price, minute, second in [(100.0, 15, 0), (105.0, 15, 30),
                                  (98.0, 16, 0), (102.0, 17, 0)]:
        assert builder.add_tick(tick(price, 9, minute, second)) == []
    forming = builder.forming
    assert forming is not None
    assert (forming.open, forming.high, forming.low, forming.close) == (100.0, 105.0, 98.0, 102.0)
    assert forming.closed is False
    assert forming.tick_count == 4


def test_a_forming_candle_is_never_reported_as_closed():
    """The central no-look-ahead guarantee."""
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15))
    assert builder.closed_candles == ()
    assert builder.last_closed is None
    assert builder.forming is not None and builder.forming.closed is False


def test_bar_closes_only_when_the_next_bucket_is_reached():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15))
    builder.add_tick(tick(101.0, 9, 19, 59))
    assert builder.closed_candles == ()

    closed = builder.add_tick(tick(102.0, 9, 20, 1))
    assert len(closed) == 1
    assert closed[0].start == ist(9, 15)
    assert closed[0].closed is True
    assert closed[0].close == 101.0        # 09:20 tick belongs to the NEXT bar
    assert builder.forming is not None and builder.forming.open == 102.0


def test_the_0915_bar_is_only_analysable_after_0920():
    """Stated requirement, asserted directly."""
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(24800.0, 9, 15))
    builder.add_tick(tick(24850.0, 9, 18))

    assert builder.close_due(ist(9, 19, 59)) == []
    assert builder.close_due(ist(9, 20, 0)) == []        # inside the grace period
    sealed = builder.close_due(ist(9, 20, 2))
    assert len(sealed) == 1 and sealed[0].start == ist(9, 15)


def test_close_due_seals_when_ticks_stop_arriving():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15))
    assert len(builder.close_due(ist(9, 25))) == 1
    assert builder.forming is None
    assert builder.close_due(ist(9, 30)) == []   # nothing left to seal


# ------------------------------------------------- messy real-world tick streams

def test_duplicate_ticks_are_counted_and_ignored():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    identical = tick(100.0, 9, 15, 10)
    builder.add_tick(identical)
    builder.add_tick(identical)
    builder.add_tick(identical)
    assert builder.duplicate_ticks == 2
    assert builder.forming is not None and builder.forming.tick_count == 1


def test_a_repeated_price_at_a_new_time_is_not_a_duplicate():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15, 10))
    builder.add_tick(tick(100.0, 9, 15, 11))
    assert builder.duplicate_ticks == 0
    assert builder.forming is not None and builder.forming.tick_count == 2


def test_late_ticks_never_rewrite_a_sealed_candle():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15))
    builder.add_tick(tick(110.0, 9, 21))          # seals 09:15 at close 100
    sealed = builder.last_closed
    assert sealed is not None and sealed.close == 100.0

    builder.add_tick(tick(999.0, 9, 17))          # a very late 09:15 tick
    assert builder.late_ticks == 1
    assert builder.last_closed is not None
    assert builder.last_closed.close == 100.0     # unchanged
    assert builder.last_closed.high == 100.0


def test_gaps_are_counted_but_never_fabricated():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15))
    builder.add_tick(tick(120.0, 9, 35))          # three empty buckets skipped
    assert builder.gap_buckets == 3
    assert [candle.start for candle in builder.closed_candles] == [ist(9, 15)]


def test_ticks_for_another_instrument_are_ignored():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    assert builder.add_tick(tick(100.0, 9, 15, key="NSE_INDEX|India VIX")) == []
    assert builder.forming is None


# -------------------------------------------------------------------- volume

def test_cumulative_volume_becomes_a_per_bar_increment():
    builder = CandleBuilder("NSE_FO|1", 5, has_volume=True)
    key = "NSE_FO|1"
    builder.add_tick(tick(100.0, 9, 15, 0, volume=1_000, key=key))   # anchor only
    builder.add_tick(tick(101.0, 9, 15, 30, volume=1_500, key=key))
    builder.add_tick(tick(102.0, 9, 16, 0, volume=1_800, key=key))
    assert builder.forming is not None
    assert builder.forming.volume == 800          # 1500-1000 plus 1800-1500


def test_volume_counter_reset_does_not_produce_a_negative_bar():
    builder = CandleBuilder("NSE_FO|1", 5, has_volume=True)
    key = "NSE_FO|1"
    builder.add_tick(tick(100.0, 9, 15, 0, volume=5_000, key=key))
    builder.add_tick(tick(101.0, 9, 15, 30, volume=100, key=key))    # reset
    assert builder.forming is not None and builder.forming.volume == 0


def test_index_builder_reports_volume_as_not_real():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 15, volume=99_999))
    assert builder.volume_is_real is False
    assert builder.forming is not None and builder.forming.volume == 0


def test_reconnect_reanchors_volume_instead_of_double_counting():
    builder = CandleBuilder("NSE_FO|1", 5, has_volume=True)
    key = "NSE_FO|1"
    builder.add_tick(tick(100.0, 9, 15, 0, volume=1_000, key=key))
    builder.add_tick(tick(101.0, 9, 15, 10, volume=1_200, key=key))
    builder.reset_volume_anchor()
    builder.add_tick(tick(102.0, 9, 15, 20, volume=9_000, key=key))
    assert builder.forming is not None and builder.forming.volume == 200


# -------------------------------------------------------------------- seeding

def test_seed_marks_bars_closed_and_keeps_them_ordered(make_candle):
    builder = CandleBuilder(KEY, 5, has_volume=False)
    seeds = [make_candle(25, 3, 4, 2, 3, closed=False),
             make_candle(15, 1, 2, 0.5, 1, closed=False),
             make_candle(20, 2, 3, 1.5, 2, closed=False)]
    assert builder.seed(seeds) == 3
    assert [candle.start for candle in builder.closed_candles] == [
        ist(9, 15), ist(9, 20), ist(9, 25)]
    assert all(candle.closed for candle in builder.closed_candles)


def test_seed_refuses_bars_that_overlap_the_forming_bucket(make_candle):
    """Importing a bar the live stream is still building would be look-ahead."""
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 9, 20))
    assert builder.seed([make_candle(20, 1, 2, 0.5, 1), make_candle(15, 1, 2, 0.5, 1)]) == 1
    assert [candle.start for candle in builder.closed_candles] == [ist(9, 15)]


def test_seed_ignores_duplicates_of_known_bars(make_candle):
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.seed([make_candle(15, 1, 2, 0.5, 1)])
    assert builder.seed([make_candle(15, 9, 9, 9, 9)]) == 0
    assert builder.closed_candles[0].open == 1


# ------------------------------------------------------- broker row conversion

def test_rows_from_the_v3_candle_api_convert_correctly():
    rows = [
        ["2026-09-28T09:15:00+05:30", 24800.0, 24850.0, 24790.0, 24840.0, 0, 0],
        ["2026-09-28T09:20:00+05:30", 24840.0, 24880.0, 24830.0, 24875.0, 0, 0],
    ]
    candles = candles_from_rows(KEY, 5, rows, has_volume=False)
    assert len(candles) == 2
    assert candles[0].start == ist(9, 15)
    assert candles[0].closed is True
    assert candles[1].close == 24875.0


def test_malformed_candle_rows_are_dropped_not_guessed():
    rows = [
        ["2026-09-28T09:15:00+05:30", 24800.0, 24850.0, 24790.0, 24840.0, 0],
        ["not-a-date", 1, 2, 3, 4, 5],
        ["2026-09-28T09:20:00+05:30", "x", 2, 3, 4, 5],
        ["2026-09-28T09:25:00+05:30", 10, 1, 20, 4, 5],       # high below low
        ["2026-09-28T09:30:00+05:30", 0, 1, 0, 1, 5],         # non-positive open
        [],
    ]
    assert len(candles_from_rows(KEY, 5, rows, has_volume=False)) == 1


def test_rows_are_returned_in_chronological_order():
    rows = [
        ["2026-09-28T09:25:00+05:30", 3, 4, 2, 3, 0],
        ["2026-09-28T09:15:00+05:30", 1, 2, 1, 1, 0],
        ["2026-09-28T09:20:00+05:30", 2, 3, 2, 2, 0],
    ]
    candles = candles_from_rows(KEY, 5, rows, has_volume=False)
    assert [candle.start.minute for candle in candles] == [15, 20, 25]


# ------------------------------------------------------------------ resampling

def test_resample_aggregates_whole_groups_only():
    rows = [[f"2026-09-28T09:{minute:02d}:00+05:30",
             100 + minute, 105 + minute, 95 + minute, 102 + minute, 10]
            for minute in range(15, 27)]      # 12 one-minute bars: 09:15..09:26
    minute_candles = candles_from_rows(KEY, 1, rows, has_volume=True)
    five = resample(minute_candles, 5)

    # 09:15-09:19 and 09:20-09:24 are complete; 09:25-09:26 is withheld.
    assert [candle.start for candle in five] == [ist(9, 15), ist(9, 20)]
    assert five[0].open == minute_candles[0].open
    assert five[0].close == minute_candles[4].close
    assert five[0].high == max(candle.high for candle in minute_candles[:5])
    assert five[0].low == min(candle.low for candle in minute_candles[:5])
    assert five[0].volume == sum(candle.volume for candle in minute_candles[:5])


def test_resample_skips_forming_bars():
    rows = [[f"2026-09-28T09:{minute:02d}:00+05:30", 1, 2, 0.5, 1, 0]
            for minute in range(15, 20)]
    candles = candles_from_rows(KEY, 1, rows, has_volume=False)
    candles[2].closed = False
    assert resample(candles, 5) == []


def test_resample_rejects_a_non_multiple_interval(make_candle):
    with pytest.raises(ValueError):
        resample([make_candle(15, 1, 2, 0.5, 1, interval=2)], 5)


def test_resample_of_nothing_is_empty():
    assert resample([], 5) == []


# ----------------------------------------------------------------- market close

def test_flush_seals_a_partial_bar_at_market_close():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    builder.add_tick(tick(100.0, 15, 26))
    sealed = builder.flush()
    assert len(sealed) == 1 and sealed[0].closed is True
    assert builder.forming is None
    assert builder.flush() == []


def test_stats_expose_stream_quality():
    builder = CandleBuilder(KEY, 5, has_volume=False)
    repeated = tick(100.0, 9, 15)
    builder.add_tick(repeated)
    builder.add_tick(repeated)
    builder.add_tick(tick(101.0, 9, 35))
    stats = builder.stats()
    assert stats["duplicate_ticks"] == 1
    assert stats["gap_buckets"] == 3
    assert stats["closed"] == 1
