"""What would have happened: outcomes of candidate signals that were not traded.

Every filter costs something. The risk engine and AI layer block candidates
for good reasons, but without measuring what those candidates would have done
there is no evidence that a filter saves money rather than discarding winners.

For each setup that did not become a paper trade — blocked by risk, vetoed by
the AI review, or rejected by a signal filter after its evidence had cleared
the thresholds — this replays the contract it would have used through the
option-chain quotes recorded *after* the decision:

* entry at the first recorded ask at or after the signal (LTP if no ask),
* exit at the bid when spot first crosses the plan's stop or target 1,
  otherwise at the last quote before the mandatory exit time,
* charges for one lot deducted, exactly as for a real paper trade.

Only recorded quotes are used, never interpolated ones. A candidate without a
quote in the following few minutes is reported as unpriced, not estimated.

23 Nov (rc-.47): the option chain is recorded once per analysis cycle (every
5 minutes), not once a minute. Checking stops only at those samples missed
stops touched and reversed in between (the 23 Nov 09:30 PUT showed +3,199 but
was stopped within 30 seconds). Where today's 1-minute NIFTY bars exist, the
stop and target are now checked on every minute's high and low; a minute that
touches both counts as the STOP. Where recorded option ticks exist for the
contract, entry uses the first tick ask and the exit uses the worst bid of the
stop minute or the last bid of the target minute. Otherwise the 5-minute chain
samples are used as before.

Consecutive candidates on the same contract overlap heavily, so each is a
separate what-if, not a series of trades that could all have been taken. The
report therefore also gives a sequential figure: one position at a time, in
time order, skipping candidates blocked only by the entry window or cutoff.
"""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from app.config.settings import Settings
from app.positions import charges
from app.storage.csv_store import CsvStore
from app.utils.time_utils import TimeError, combine, parse_iso

# An entry quote must exist within this long of the decision.
_MAX_ENTRY_DELAY = timedelta(minutes=3)
_CHECKPOINTS = (15, 30, 60)
_INDEX_KEY = "NSE_INDEX|Nifty 50"
_MINUTE = timedelta(minutes=1)
_SECOND = timedelta(seconds=1)
# A held-to-cutoff exit needs a bid recorded this close to the cutoff (chain: every 5 min).
_TIME_EXIT_FRESHNESS = timedelta(minutes=10)
# Blocks that no rule change could lift: never part of the sequential figure.
_UNTRADEABLE = ("before the entry window", "past the new-entry cutoff")


@dataclass(frozen=True)
class BlockedOutcome:
    decided_at: datetime
    direction: str
    instrument_key: str
    strike: str
    stage: str              # what stopped it: RISK, AI, or NOT_ALERTED
    reason: str
    entry_premium: float | None = None
    exit_premium: float | None = None
    exit_at: datetime | None = None
    outcome: str = "UNPRICED"   # TARGET | STOP | TIME | UNPRICED
    best_premium: float | None = None
    worst_premium: float | None = None
    after: tuple[float | None, ...] = ()
    lot_size: int = 0
    net_per_lot: float | None = None
    # rc-.47: decided inside the configured new-entry window (start <= t < cutoff), so a
    # rule change could have let it trade; only these enter the sequential figure.
    in_window: bool = True


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _quotes(store: CsvStore) -> dict[str, list[tuple[datetime, float, float | None, float | None]]]:
    """instrument_key -> [(time, spot, bid_or_ltp, ask_or_ltp)] in time order."""
    series: dict[str, list] = defaultdict(list)
    for row in store.read("option_chain.csv"):
        stamp = _time(row.get("timestamp"))
        spot = _float(row.get("spot"))
        if stamp is None or spot is None:
            continue
        for side in ("ce", "pe"):
            key = row.get(f"{side}_instrument_key")
            if not key:
                continue
            ltp = _float(row.get(f"{side}_ltp"))
            bid = _float(row.get(f"{side}_bid")) or ltp
            ask = _float(row.get(f"{side}_ask")) or ltp
            if bid is None and ask is None:
                continue
            series[key].append((stamp, spot, bid, ask))
    for values in series.values():
        values.sort(key=lambda item: item[0])
    return series


def _minute_bars(store: CsvStore) -> list[tuple[datetime, float, float]]:
    """Today's 1-minute NIFTY bars as (start, high, low), time ordered."""
    bars = []
    for row in store.read("candles_1m.csv"):
        if row.get("instrument_key") != _INDEX_KEY:
            continue
        start, high, low = _time(row.get("timestamp")), _float(row.get("high")), _float(row.get("low"))
        if start is not None and high is not None and low is not None:
            bars.append((start, high, low))
    bars.sort(key=lambda item: item[0])
    return bars


def _positive(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _ticks(store: CsvStore, wanted: set[str]) -> dict[str, list[tuple[datetime, float | None, float | None]]]:
    """Recorded option ticks (quote_observations.jsonl) for the wanted contracts:
    instrument -> [(received, bid, ask)] in time order. A damaged line is skipped;
    an unreadable file means no ticks (the chain samples are used instead)."""
    series: dict[str, list] = defaultdict(list)
    target = store.path("quote_observations.jsonl")
    if not wanted:
        return series
    markers = {key: f'"{key}"' for key in wanted}
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"tick"' not in line:
                    continue
                key = next((k for k, m in markers.items() if m in line), None)
                if key is None:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("kind") != "tick" or row.get("instrument") != key:
                    continue
                stamp = _time(row.get("recv"))
                bid, ask = _positive(row.get("bid")), _positive(row.get("ask"))
                if stamp is not None and (bid is not None or ask is not None):
                    series[key].append((stamp, bid, ask))
    except OSError:             # missing, locked or unreadable: chain samples only
        return defaultdict(list)
    for values in series.values():
        values.sort(key=lambda item: item[0])
    return series


def _time(text) -> datetime | None:
    if text is not None and not isinstance(text, str):
        return None             # a damaged record (e.g. a numeric time) is skipped, not fatal
    try:
        return parse_iso(text or "")
    except (TimeError, TypeError, ValueError):
        return None


def _stage(row: dict[str, str]) -> tuple[str, str] | None:
    """Why a setup was not traded, or None when it was not a declined entry.

    * RISK: the risk engine ran and blocked it.
    * NOT_ALERTED: risk passed but the alert was suppressed (e.g. a duplicate).
    * AI: the deterministic layer proposed it and the AI review vetoed it.
    * FILTER: the evidence cleared its thresholds but a signal filter (regime,
      room to the next level, chasing an extended move) rejected it.

    HOLD and EXIT rows carry a candidate too, but those cycles were managing an
    open position rather than declining a new one.
    """
    final = row.get("final_decision") or ""
    if final not in ("SIGNAL_BLOCKED", "NO_TRADE"):
        return None
    reasons = (row.get("risk_reasons") or "").strip()
    risk = row.get("risk_decision") or ""
    if risk == "BLOCKED":
        return "RISK", reasons or "risk engine block"
    if risk == "PASS":
        return "NOT_ALERTED", (row.get("notes") or "alert not sent").strip()
    if row.get("candidate") in ("CALL_CANDIDATE", "PUT_CANDIDATE"):
        ai = (row.get("ai_decision") or "").strip()
        return "AI", f"AI verdict {ai or 'unavailable'}"
    return "FILTER", reasons or "signal filter"


def reason_group(reason: str) -> str:
    """Collapse numbers so 'reward/risk 1.22 below...' and '1.09' group together."""
    return re.sub(r"\d[\d,.]*", "#", reason.split(" | ")[0]).strip()


def _minute_trigger(call: bool, stop: float | None, target: float | None, entered: datetime,
                    cutoff: datetime, minutes) -> tuple[str, datetime] | None:
    """(kind, minute start) of the first 1-minute bar after entry that crosses the stop
    or target; a bar touching both is the STOP. When the entry falls inside a minute,
    that minute's high/low may predate it: a stop touch still counts and a target touch
    alone does not (a deliberate bias AGAINST the what-if, so it never overstates).
    ("UNKNOWN", t) when a gap or a missing tail leaves the first exit unknown: the
    outcome is then left unpriced rather than guessed from sparser data. ("TIME", cutoff) when nothing is crossed. None when the bars do not
    cover entry -> cutoff without gaps (the caller then uses the chain samples)."""
    first = entered.replace(second=0, microsecond=0)
    partial = entered != first       # entry inside the minute: its high/low may predate it
    bars = [bar for bar in minutes if first <= bar[0] < cutoff]
    if not bars:
        return "UNKNOWN", first     # the session has minute bars but none here: a data gap
    if bars[0][0] != first:
        return "UNKNOWN", first     # the entry minute is missing: the first exit is unknown
    expected = first
    for start, high, low in bars:
        if start != expected:
            return "UNKNOWN", start  # a gap before any exit: what happened in it is unknown
        expected = start + _MINUTE
        stopped = stop is not None and (low <= stop if call else high >= stop)
        reached = target is not None and (high >= target if call else low <= target)
        if partial and start == first and not stopped:
            continue
        if stopped:
            return "STOP", start
        if reached:
            return "TARGET", start
    if expected < cutoff:
        return "UNKNOWN", expected  # the bars end before the cutoff: the rest is unknown
    return "TIME", cutoff


def _simulate(row: dict[str, str], quotes, settings: Settings,
              lot_size: int, minutes=None, ticks=None) -> BlockedOutcome | None:
    decided = _time(row.get("timestamp"))
    key = row.get("selected_contract") or ""
    option_type = row.get("option_type") or ""
    stage_reason = _stage(row)
    # The recorded contract fixes the direction, including for FILTER rows
    # whose candidate column reads NO_TRADE.
    if (decided is None or not key or stage_reason is None
            or option_type not in ("CE", "PE")):
        return None
    cutoff = combine(decided.date(), settings.risk.mandatory_exit_time)
    if decided >= cutoff:
        return None     # could never have been held; nothing to learn
    call = option_type == "CE"
    stage, reason = stage_reason
    clock = decided.timetz().replace(tzinfo=None)
    base = dict(decided_at=decided, direction="CALL" if call else "PUT",
                instrument_key=key, strike=row.get("strike") or "",
                stage=stage, reason=reason, lot_size=lot_size,
                in_window=(settings.risk.new_entry_start_time <= clock
                           < settings.risk.new_entry_cutoff_time))

    stop, target = _float(row.get("stop")), _float(row.get("target1"))
    later = [item for item in quotes.get(key, ()) if item[0] >= decided]
    tick_path = [item for item in (ticks or {}).get(key, ()) if decided <= item[0] <= cutoff]
    # Entry: the first executable ask within the entry delay; a tick first, else the chain.
    entry, entered = None, None
    # the journal stamps decisions to whole seconds: a tick must be at least 1 s later
    tick_entry = next(((stamp, ask) for stamp, _, ask in tick_path
                       if decided + _SECOND <= stamp <= decided + _MAX_ENTRY_DELAY and ask is not None), None)
    chain_entry = next(((stamp, ask) for stamp, _, _, ask in later
                        if stamp - decided <= _MAX_ENTRY_DELAY and ask is not None), None)
    if tick_entry is not None and (chain_entry is None or tick_entry[0] <= chain_entry[0]):
        entered, entry = tick_entry
    elif chain_entry is not None:
        entered, entry = chain_entry
    if entry is None or entered >= cutoff:
        return BlockedOutcome(**base)
    # the simulated FILL must also fall before the new-entry cutoff (Codex rc-.47 round 5)
    base["in_window"] = base["in_window"] and (
        entered.timetz().replace(tzinfo=None) < settings.risk.new_entry_cutoff_time)

    path = [item for item in later if item[0] <= cutoff]          # chain samples, for checkpoints
    after_chain = [item for item in path if item[0] > entered]
    after_ticks = [item for item in tick_path if item[0] > entered]

    def bid_from(start: datetime, worst: bool, end: datetime | None = None):
        """(time, bid) inside [start, end): the worst/last tick bid, else a chain bid
        sampled in that window. None when nothing was recorded there: a later quote
        could credit a rebound after the trigger (Codex rc-.47 round 4)."""
        window = [(s, b) for s, b, _ in after_ticks if s >= start and s < end and b is not None]
        if window:
            pick = min(window, key=lambda item: item[1]) if worst else window[-1]
            return end, pick[1]
        chain = [(s, b) for s, _, b, _ in after_chain if start <= s < end and b is not None]
        if chain:
            pick = min(chain, key=lambda item: item[1]) if worst else chain[-1]
            return end, pick[1]
        return None

    exit_premium, exit_at, outcome = None, None, "TIME"
    found = _minute_trigger(call, stop, target, entered, cutoff, minutes) if minutes else None
    if found is not None and found[0] == "UNKNOWN":
        return BlockedOutcome(**base, entry_premium=entry)
    if found is not None and found[0] != "TIME":
        outcome, start = found
        priced = bid_from(max(start, entered), worst=outcome == "STOP", end=start + _MINUTE)
        if priced is not None:
            exit_at, exit_premium = priced
    else:
        if found is None:       # no complete 1-minute coverage: 5-minute chain samples
            for stamp, spot, bid, _ in after_chain:
                stopped = stop is not None and (spot <= stop if call else spot >= stop)
                reached = target is not None and (spot >= target if call else spot <= target)
                if not (stopped or reached):
                    continue
                outcome = "STOP" if stopped else "TARGET"
                # the sample's own bid prices it (Codex rc-.47 rounds 8-9)
                if bid is None:         # no bid at the trigger: a later tick could be a rebound
                    return BlockedOutcome(**base, entry_premium=entry)
                exit_at, exit_premium = stamp, bid
                break
        if exit_at is None:     # held to the cutoff: the latest bid recorded by then
            last_tick = next(((s, b) for s, b, _ in reversed(after_ticks) if b is not None), None)
            last_chain = next(((s, b) for s, _, b, _ in reversed(after_chain) if b is not None), None)
            options = [item for item in (last_tick, last_chain)
                       if item is not None and item[0] >= cutoff - _TIME_EXIT_FRESHNESS]
            if options:
                # valued at the latest bid, but the position is held until the cutoff
                exit_premium = max(options, key=lambda item: item[0])[1]
                exit_at = cutoff
            outcome = "TIME"
    if exit_premium is None or exit_at is None:
        return BlockedOutcome(**base, entry_premium=entry)

    held = ([bid for stamp, _, bid, _ in path if entered <= stamp <= exit_at and bid is not None]
            + [bid for stamp, bid, _ in tick_path if entered <= stamp <= exit_at and bid is not None])
    after = []
    for minutes_after in _CHECKPOINTS:
        moment = decided + timedelta(minutes=minutes_after)
        seen = [bid for stamp, _, bid, _ in path if stamp <= moment and bid is not None]
        after.append(seen[-1] if seen and path and moment <= path[-1][0] else None)

    net = None
    if exit_premium is not None:
        net = ((exit_premium - entry) * lot_size
               - charges.round_trip_charges(entry, exit_premium, lot_size, settings))
    return BlockedOutcome(
        **base, entry_premium=entry, exit_premium=exit_premium, exit_at=exit_at,
        outcome=outcome, best_premium=max(held) if held else None,
        worst_premium=min(held) if held else None, after=tuple(after),
        net_per_lot=net,
    )


def evaluate(settings: Settings, store: CsvStore,
             lot_size: int | None = None) -> list[BlockedOutcome]:
    """Every untraded candidate of the day, in time order."""
    size = lot_size or settings.risk.lot_size
    quotes = _quotes(store)
    # A candle can be journalled twice after a restart; the newest row wins.
    latest: dict[str, dict[str, str]] = {}
    for row in store.read("signals.csv"):
        latest[row.get("candle_start") or row.get("timestamp") or ""] = row
    minutes = _minute_bars(store)
    wanted = {row.get("selected_contract") or "" for row in latest.values()} - {""}
    ticks = _ticks(store, wanted)
    results = []
    for row in latest.values():
        outcome = _simulate(row, quotes, settings, size, minutes=minutes, ticks=ticks)
        if outcome is not None:
            results.append(outcome)
    return sorted(results, key=lambda item: item.decided_at)


def sequential(outcomes: Sequence[BlockedOutcome]) -> tuple[int, float, int]:
    """First-come, one position at a time: whenever the slot is free, the earliest
    candidate with an executable ask is taken (not the best possible selection; an
    early loser can displace a later winner). Chosen by ENTRY eligibility only:
    whether its exit can later be priced is not known at entry. Returns (trades,
    net of the valued ones, trades that could not be valued). An unvalued trade's
    holding period is unknown, so nothing after it is taken (conservative).
    Blocks that no rule change could lift (entry window, cutoff) are left out."""
    free_at, taken, total, unvalued = None, 0, 0.0, 0
    for item in sorted(outcomes, key=lambda o: o.decided_at):
        if item.entry_premium is None:
            continue
        if not item.in_window or any(text in item.reason for text in _UNTRADEABLE):
            continue
        if free_at is not None and item.decided_at < free_at:
            continue
        taken += 1
        if item.net_per_lot is None or item.exit_at is None:
            unvalued += 1
            break
        total += item.net_per_lot
        free_at = item.exit_at
    return taken, total, unvalued


def outcome_row(item: BlockedOutcome) -> tuple[object, ...]:
    """Matches storage.csv_store.BLOCKED_OUTCOME_HEADER."""
    after = list(item.after) + [None] * (len(_CHECKPOINTS) - len(item.after))
    return (
        item.decided_at.isoformat(), item.direction, item.instrument_key, item.strike,
        item.stage, item.reason, item.entry_premium, *after,
        item.best_premium, item.worst_premium, item.outcome,
        item.exit_at.isoformat() if item.exit_at else None, item.exit_premium,
        item.lot_size, None if item.net_per_lot is None else round(item.net_per_lot, 2),
    )


def render(outcomes: Sequence[BlockedOutcome]) -> str:
    if not outcomes:
        return "BLOCKED SIGNALS\n- none: every candidate was traded, or there were none"
    priced = [item for item in outcomes if item.net_per_lot is not None]
    lines = ["BLOCKED SIGNALS (sampled what-if, 1 lot each, modelled charges deducted)",
             "Not executable strategy P&L: overlapping scenarios, no portfolio capital constraint.",
             "Uses the plan's stop/target 1, not all production exits. Checked on 1-minute NIFTY",
             "highs/lows where recorded (a minute touching both = STOP), otherwise on 5-minute chain",
             "samples, which can miss a stop. Missing bid/ask may fall back to LTP; fills are not verified."]
    for item in outcomes:
        result = ("unpriced" if item.net_per_lot is None
                  else f"{item.outcome:<6} {item.net_per_lot:>+8,.0f}")
        lines.append(f"- {item.decided_at:%H:%M} {item.direction:<4} {item.strike:>7} "
                     f"{result}  [{item.stage}] {item.reason}")
    if priced:
        winners = sum(1 for item in priced if item.net_per_lot > 0)
        lines.append(f"Priced {len(priced)}: {winners} positive sampled outcomes. Overlapping "
                     "what-ifs on the same move, not tradeable as a series.")
    taken, total, unvalued = sequential(outcomes)
    if taken:
        lines.append(f"Sequential (one position at a time, no day limits): {taken} trade(s), "
                     f"net {total:+,.0f} for 1 lot (taking the first candidate whenever the slot "
                     "was free). Use this, not the overlapping sum above."
                     + (f" INCOMPLETE: trade {taken} could not be valued; nothing after it "
                        "is counted." if unvalued else ""))
    by_stage: dict[str, list[float]] = defaultdict(list)
    for item in priced:
        label = (f"{item.stage}: {reason_group(item.reason)[:60]}"
                 if item.stage in ("RISK", "FILTER") else item.stage)
        by_stage[label].append(item.net_per_lot)
    for label, values in sorted(by_stage.items(), key=lambda pair: -len(pair[1])):
        lines.append(f"  {label}: n={len(values)}, average {sum(values) / len(values):+,.0f}/lot")
    return "\n".join(lines)


def write(settings: Settings, store: CsvStore,
          lot_size: int | None = None) -> list[BlockedOutcome]:
    """Evaluate and persist. The file is rebuilt, never appended to twice."""
    outcomes = evaluate(settings, store, lot_size)
    target = store.path("blocked_outcomes.csv")
    try:
        target.unlink(missing_ok=True)
    except OSError:
        return outcomes
    store.append("blocked_outcomes.csv", [outcome_row(item) for item in outcomes])
    return outcomes
