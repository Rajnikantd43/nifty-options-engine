from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_replay import replay_at, replay_recorded_day


START = datetime(2026, 10, 8, 9, 15, tzinfo=IST)
KEY = "NSE_INDEX|Nifty 50"


def make_bars(highs, lows=None):
    lows = lows or [high - 4 for high in highs]
    return [Candle(KEY, START + timedelta(minutes=5 * i), 5,
                   (high + low) / 2, high, low, (high + low) / 2, closed=True)
            for i, (high, low) in enumerate(zip(highs, lows))]


def test_replay_is_deterministic_and_future_rows_do_not_change_past_snapshot():
    bars = make_bars([101, 103, 110, 106, 104, 108, 112])
    as_of = bars[4].start + timedelta(minutes=5)

    past = replay_at(bars[:5], as_of=as_of, source_data_id="source-prefix")
    with_future = replay_at(bars, as_of=as_of, source_data_id="source-prefix")
    repeated = replay_at(bars[:5], as_of=as_of, source_data_id="source-prefix")

    assert past == with_future == repeated
    assert past.snapshot_id == repeated.snapshot_id
    assert past.feature_fingerprint == repeated.feature_fingerprint


def test_delayed_pivot_is_emitted_only_after_confirmation_and_then_stable():
    bars = make_bars([101, 103, 110, 106, 104, 108, 112])
    before_confirmation = bars[3].start + timedelta(minutes=5)
    at_confirmation = bars[4].start + timedelta(minutes=5)

    before = replay_at(bars, as_of=before_confirmation, source_data_id="fixed-source")
    after = replay_at(bars, as_of=at_confirmation, source_data_id="fixed-source")
    later = replay_at(bars, as_of=bars[5].start + timedelta(minutes=5),
                      source_data_id="fixed-source")
    high_before = [e for e in before.events if e.event_type == "SWING_HIGH"]
    high_after = [e for e in after.events if e.event_type == "SWING_HIGH"]
    high_later = [e for e in later.events if e.event_id in {item.event_id for item in high_after}]

    assert not high_before
    assert high_after
    assert high_after[0].availability_timestamp == at_confirmation
    assert replace(high_after[0], snapshot_id="") == replace(high_later[0], snapshot_id="")


def test_later_gap_changes_snapshot_quality_not_prior_event_quality():
    bars = make_bars([101, 103, 110, 106, 104, 108, 112])
    as_of_confirmed = bars[4].start + timedelta(minutes=5)
    before_gap = replay_at(bars[:5], as_of=as_of_confirmed, source_data_id="same-data-id")
    gapped = [*bars[:5], replace(bars[5], start=bars[5].start + timedelta(minutes=5))]
    after_gap = replay_at(gapped, as_of=gapped[-1].start + timedelta(minutes=5),
                          source_data_id="same-data-id")

    before_events = {event.event_id: event for event in before_gap.events}
    after_events = {event.event_id: event for event in after_gap.events}
    shared = before_events.keys() & after_events.keys()

    assert shared
    assert "INPUT_INCOMPLETE" in after_gap.quality_flags
    assert all(replace(before_events[event_id], snapshot_id="") ==
               replace(after_events[event_id], snapshot_id="") for event_id in shared)
    assert all(not hasattr(event, "action") for event in after_gap.events)


def test_recorded_pre_holdout_replay_uses_only_exact_snapshot_time(tmp_path):
    day = "2026-10-08"
    folder = tmp_path / day
    folder.mkdir()
    (folder / "market_snapshots.csv").write_text(
        "timestamp,candle_start\n"
        "2026-10-08T09:35:02+05:30,2026-10-08T09:30:00+05:30\n"
        "2026-10-08T09:40:02+05:30,2026-10-08T09:35:00+05:30\n",
        encoding="utf-8",
    )
    candle_rows = ["timestamp,instrument_key,interval_minutes,open,high,low,close,volume,closed"]
    for index, candle in enumerate(make_bars([101, 103, 110, 106, 104, 108])):
        candle_rows.append(
            f"{candle.start.isoformat()},{KEY},5,{candle.open},{candle.high},{candle.low},{candle.close},0,true")
    (folder / "candles_5m.csv").write_text("\n".join(candle_rows) + "\n", encoding="utf-8")

    runs = replay_recorded_day(day, data_root=tmp_path,
                               snapshot_timestamps=("2026-10-08T09:35:02+05:30",
                                                    "2026-10-08T09:40:02+05:30"))

    assert len(runs) == 2
    assert all(run.replay_parity for run in runs)
    assert runs[0].as_of.isoformat() == "2026-10-08T09:35:02+05:30"
    assert runs[0].candle_count == 4
    assert runs[0].snapshot.snapshot_id != runs[1].snapshot.snapshot_id
    assert not runs[0].source_rows_reordered
    first_ids = {event.event_id for event in runs[0].snapshot.events}
    second_ids = {event.event_id for event in runs[1].snapshot.events}
    assert first_ids <= second_ids
    assert set(runs[1].newly_available_event_ids) == second_ids - first_ids
    assert set(runs[1].newly_available_event_ids) <= {event.event_id for event in runs[1].snapshot.events}


def test_replay_marks_source_row_order_repair_and_refuses_duplicate_timestamps(tmp_path):
    day = "2026-10-08"
    folder = tmp_path / day
    folder.mkdir()
    (folder / "market_snapshots.csv").write_text(
        "timestamp,candle_start\n2026-10-08T09:40:02+05:30,2026-10-08T09:35:00+05:30\n",
        encoding="utf-8",
    )
    rows = make_bars([101, 103, 110, 106, 104, 108])
    rows[4], rows[3] = rows[3], rows[4]
    header = "timestamp,instrument_key,interval_minutes,open,high,low,close,volume,closed"
    data = [f"{bar.start.isoformat()},{KEY},5,{bar.open},{bar.high},{bar.low},{bar.close},0,true"
            for bar in rows]
    candle_path = folder / "candles_5m.csv"
    candle_path.write_text("\n".join([header, *data]) + "\n", encoding="utf-8")

    run = replay_recorded_day(day, data_root=tmp_path,
                              snapshot_timestamps=("2026-10-08T09:40:02+05:30",))[0]
    assert run.source_rows_reordered
    assert "SOURCE_ROWS_REORDERED_BY_TIMESTAMP" in run.snapshot.quality_flags
    assert run.replay_parity

    rows.insert(4, rows[3])
    data = [f"{bar.start.isoformat()},{KEY},5,{bar.open},{bar.high},{bar.low},{bar.close},0,true"
            for bar in rows]
    candle_path.write_text("\n".join([header, *data]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate recorded candle"):
        replay_recorded_day(day, data_root=tmp_path,
                            snapshot_timestamps=("2026-10-08T09:40:02+05:30",))


def test_replay_refuses_protected_forward_dates_before_reading_files(tmp_path):
    with pytest.raises(ValueError, match="protected"):
        replay_recorded_day("2026-10-12", data_root=tmp_path)
