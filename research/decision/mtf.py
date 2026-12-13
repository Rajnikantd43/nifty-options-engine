"""Deterministic multi-timeframe bars built from CLOSED 5-minute bars only.

A higher-timeframe bar is emitted only when (a) it has ended at or before `as_of`
and (b) every constituent 5-minute bar is present. A bar still forming, or one with
a missing constituent, is reported as excluded with a reason, never filled or
used as a closed observation. Session-anchored at 09:15 IST; regular session only.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

SESSION_OPEN = (9, 15)
BASE_MINUTES = 5


@dataclass(frozen=True)
class Bar:
    start: datetime
    open: float
    high: float
    low: float
    close: float
    minutes: int

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.minutes)


def _anchor(start: datetime, minutes: int) -> datetime:
    """Start of the higher-timeframe bucket containing `start` (session-anchored)."""
    session = start.replace(hour=SESSION_OPEN[0], minute=SESSION_OPEN[1], second=0, microsecond=0)
    offset = int((start - session).total_seconds() // 60)
    if offset < 0:
        raise ValueError(f"bar {start.isoformat()} starts before the session open")
    return session + timedelta(minutes=(offset // minutes) * minutes)


def closed_bars(bars5, as_of: datetime, minutes: int):
    """(bars, excluded): `minutes`-bars closed by `as_of`, from 5m (start, o, h, l, c) tuples.

    `excluded` lists (bucket_start, reason) for buckets that are not yet closed or
    are missing constituents. Input bars that themselves end after `as_of` are ignored
    (they were not available), so the caller cannot leak a forming bar.
    """
    if minutes % BASE_MINUTES or minutes < BASE_MINUTES:
        raise ValueError("minutes must be a positive multiple of 5")
    need = minutes // BASE_MINUTES
    buckets: dict[datetime, list] = {}
    for start, o, h, l, c in sorted(bars5, key=lambda b: b[0]):
        if start + timedelta(minutes=BASE_MINUTES) > as_of:
            continue                                     # not closed at as_of: unavailable
        buckets.setdefault(_anchor(start, minutes), []).append((start, o, h, l, c))
    out, excluded = [], []
    for bucket in sorted(buckets):
        rows = buckets[bucket]
        if bucket + timedelta(minutes=minutes) > as_of:
            excluded.append((bucket, "FORMING"))
            continue
        expected = {bucket + timedelta(minutes=BASE_MINUTES * i) for i in range(need)}
        if {r[0] for r in rows} != expected:
            excluded.append((bucket, f"MISSING_CONSTITUENTS {len(rows)}/{need}"))
            continue
        out.append(Bar(bucket, rows[0][1], max(r[2] for r in rows), min(r[3] for r in rows),
                       rows[-1][4], minutes))
    return out, excluded
