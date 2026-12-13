"""Read-only, point-in-time replay for deterministic chart research features."""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Sequence

from app.market_data.models import Candle
from app.utils.time_utils import IST, parse_iso, require_aware
from research.chart_phase2 import analyze_chart
from research.chart_research_adapter import ResearchChartSnapshot, adapt_phase2_result


REPLAY_VERSION = "chart-replay/1.0.0"
DEFAULT_PROTECTED_FROM = date(2026, 10, 12)


@dataclass(frozen=True)
class ReplayObservation:
    as_of: datetime
    source_data_id: str
    candle_count: int
    snapshot: ResearchChartSnapshot
    repeated_snapshot_id: str
    replay_parity: bool
    newly_available_event_ids: tuple[str, ...]
    source_rows_reordered: bool


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _source_id(candles: Sequence[Candle], snapshot_row: dict[str, str]) -> str:
    rows = [(c.instrument_key, c.start.isoformat(), c.interval_minutes,
             c.open, c.high, c.low, c.close, c.volume, c.closed) for c in candles]
    payload = json.dumps({"candles": rows, "snapshot": snapshot_row}, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return _sha256(payload)


def _read_candles(path: Path, as_of: datetime, *, max_bars: int) -> tuple[list[Candle], bool]:
    rows: list[Candle] = []
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            start = parse_iso(row["timestamp"])
            interval = int(row["interval_minutes"])
            if start.date() != as_of.date() or start + timedelta(minutes=interval) > as_of:
                continue
            closed = row.get("closed", "true").strip().lower() == "true"
            rows.append(Candle(
                instrument_key=row["instrument_key"], start=start, interval_minutes=interval,
                open=float(row["open"]), high=float(row["high"]), low=float(row["low"]),
                close=float(row["close"]), volume=int(float(row.get("volume") or 0)),
                closed=closed,
            ))
    starts = [candle.start for candle in rows]
    if len(starts) != len(set(starts)):
        raise ValueError("duplicate recorded candle timestamps; replay refuses to deduplicate")
    source_rows_reordered = starts != sorted(starts)
    rows.sort(key=lambda candle: candle.start)
    if max_bars < 1:
        raise ValueError("max_bars must be positive")
    return rows[-max_bars:], source_rows_reordered


def _read_snapshot_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        required = {"timestamp", "candle_start"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError("market snapshot file must include timestamp and candle_start")
        rows = list(reader)
    parsed = [parse_iso(row["timestamp"]) for row in rows]
    if parsed != sorted(parsed) or len(parsed) != len(set(parsed)):
        raise ValueError("market snapshot timestamps must be strictly ordered and unique")
    return rows


def replay_recorded_day(
    day: str,
    *,
    data_root: str | Path = "data",
    snapshot_timestamps: Sequence[str] | None = None,
    protected_from: date = DEFAULT_PROTECTED_FROM,
    max_bars: int = 400,
) -> tuple[ReplayObservation, ...]:
    """Replay selected recorded market snapshots before the declared holdout.

    This is historical feature-time reconstruction using candle timestamps; it
    does not assert that feed receipt latency or engine availability matched.
    """
    replay_day = date.fromisoformat(day)
    if replay_day >= protected_from:
        raise ValueError(f"{day} is protected; replay is limited to dates before {protected_from}")
    folder = Path(data_root) / day
    snapshot_rows = _read_snapshot_rows(folder / "market_snapshots.csv")
    if snapshot_timestamps is not None:
        requested = {parse_iso(value) for value in snapshot_timestamps}
        available_rows = [row for row in snapshot_rows if parse_iso(row["timestamp"]) in requested]
        missing = requested - {parse_iso(row["timestamp"]) for row in available_rows}
        if missing:
            raise ValueError(f"requested snapshots not found: {sorted(t.isoformat() for t in missing)}")
    else:
        available_rows = snapshot_rows
    if not available_rows:
        raise ValueError("no recorded snapshots selected")

    output: list[ReplayObservation] = []
    prior_ids: set[str] = set()
    candle_path = folder / "candles_5m.csv"
    for snapshot_row in available_rows:
        as_of = parse_iso(snapshot_row["timestamp"])
        candle_start = parse_iso(snapshot_row["candle_start"])
        if candle_start + timedelta(minutes=5) > as_of:
            raise ValueError("snapshot references a candle that had not closed by snapshot time")
        candles, source_rows_reordered = _read_candles(candle_path, as_of, max_bars=max_bars)
        if not candles:
            raise ValueError(f"no closed candles available for snapshot {as_of.isoformat()}")
        source_id = _source_id(candles, snapshot_row)
        result = analyze_chart(candles, source_data_id=source_id, as_of=as_of)
        snapshot = adapt_phase2_result(result, source_data_id=source_id, as_of=as_of,
                                       instrument=candles[-1].instrument_key,
                                       timeframe=f"{candles[-1].interval_minutes}m",
                                       regime_context=snapshot_row.get("regime") or None)
        if source_rows_reordered:
            snapshot = replace(snapshot, quality_flags=tuple(sorted(
                {*snapshot.quality_flags, "SOURCE_ROWS_REORDERED_BY_TIMESTAMP"})))
        repeated_result = analyze_chart(candles, source_data_id=source_id, as_of=as_of)
        repeated = adapt_phase2_result(repeated_result, source_data_id=source_id, as_of=as_of,
                                       instrument=candles[-1].instrument_key,
                                       timeframe=f"{candles[-1].interval_minutes}m",
                                       regime_context=snapshot_row.get("regime") or None)
        if source_rows_reordered:
            repeated = replace(repeated, quality_flags=tuple(sorted(
                {*repeated.quality_flags, "SOURCE_ROWS_REORDERED_BY_TIMESTAMP"})))
        event_ids = {event.event_id for event in snapshot.events}
        new_ids = tuple(sorted(event_ids - prior_ids))
        output.append(ReplayObservation(
            as_of=as_of, source_data_id=source_id, candle_count=len(candles),
            snapshot=snapshot, repeated_snapshot_id=repeated.snapshot_id,
            replay_parity=(snapshot.snapshot_id == repeated.snapshot_id and
                           snapshot.feature_fingerprint == repeated.feature_fingerprint and
                           snapshot.events == repeated.events and
                           snapshot.quality_flags == repeated.quality_flags),
            newly_available_event_ids=new_ids,
            source_rows_reordered=source_rows_reordered,
        ))
        prior_ids = event_ids
    return tuple(output)


def replay_at(
    candles: Sequence[Candle], *, as_of: datetime, source_data_id: str,
) -> ResearchChartSnapshot:
    """Replay arbitrary read-only candles at one as-of, excluding all future bars."""
    as_of = require_aware(as_of)
    eligible = [c for c in candles if c.closed and
                c.start + timedelta(minutes=c.interval_minutes) <= as_of]
    if not eligible:
        raise ValueError("no completed candle is available at as_of")
    starts = [c.start for c in eligible]
    if len(starts) != len(set(starts)):
        raise ValueError("duplicate candle timestamps are not replayable")
    eligible.sort(key=lambda candle: candle.start)
    current_day = require_aware(as_of).date()
    session = [c for c in eligible if require_aware(c.start).date() == current_day]
    result = analyze_chart(session, source_data_id=source_data_id, as_of=as_of)
    snapshot = adapt_phase2_result(result, source_data_id=source_data_id, as_of=as_of,
                                   instrument=session[-1].instrument_key,
                                   timeframe=f"{session[-1].interval_minutes}m")
    if starts != sorted(starts):
        snapshot = replace(snapshot, quality_flags=tuple(sorted(
            {*snapshot.quality_flags, "SOURCE_ROWS_REORDERED_BY_TIMESTAMP"})))
    return snapshot
