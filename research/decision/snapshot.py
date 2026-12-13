"""As-of market snapshots from the engine's own recorded cycle inputs.

Source: data/<day>/decision_inputs.csv, written by the live engine each cycle and
decoded losslessly by app.replay.recorded_inputs (the same path replay uses). No
second snapshot schema. The snapshot ID is the SHA-256 of the exact recorded JSON.
Every snapshot is checked for look-ahead: a candle that closes after `as_of`, or a
chain fetched after it, rejects the snapshot.
"""

import hashlib
from dataclasses import dataclass
from datetime import date, timedelta

from app.replay.recorded_inputs import decode
from app.replay.replay_engine import load_candles
from app.storage.csv_store import CsvStore


class LookAheadError(ValueError):
    pass


@dataclass(frozen=True)
class AsOfSnapshot:
    snapshot_id: str
    day: str
    cycle_time: str          # journal row timestamp
    as_of: object            # datetime the engine decided at (inputs.now)
    inputs: object           # app.engine.analysis_engine.CycleInputs
    settings: object         # strategy/risk/feed settings in force at that cycle (recorded)
    lot_size: int
    ai: object               # the recorded AI decision of that cycle
    source: str = "decision_inputs.csv"
    evidence: str = "REAL_RECORDED"


def check_no_lookahead(inputs) -> None:
    now = inputs.now
    if now is None:
        raise LookAheadError("snapshot has no decision time")
    late = [c.start for c in inputs.closed_candles
            if c.start + timedelta(minutes=c.interval_minutes) > now]
    if late:
        raise LookAheadError(f"{len(late)} candle(s) close after as_of, first {late[0].isoformat()}")
    chain = inputs.option_chain
    if chain is not None and chain.fetched_at > now:
        raise LookAheadError("option chain fetched after as_of")


def load_snapshots(settings, day: date):
    """Yield (AsOfSnapshot | None, error | None) for each recorded cycle of `day`, in order."""
    store = CsvStore(settings, day)
    candles = load_candles(store, 5)
    for row in store.read("decision_inputs.csv"):
        text = row.get("input_json") or ""
        sid = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        try:
            inputs, saved, lot_size, ai, _ = decode(text, settings, candles)
            check_no_lookahead(inputs)
        except (LookAheadError, KeyError, ValueError) as error:
            yield None, (row.get("timestamp"), sid, f"{type(error).__name__}: {error}")
            continue
        yield AsOfSnapshot(sid, day.isoformat(), row.get("timestamp"), inputs.now, inputs,
                           saved, lot_size, ai), None
