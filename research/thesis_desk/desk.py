"""Thesis-desk state machine. Code, not the AI, decides when anything happens.

Per cycle:
1. Every newly closed bar is checked in order: a pending entry or requested exit fills
   at the open of the first bar that starts after the decision; the open paper position
   (a gap through the stop or target fills at the open; otherwise stop before target on
   the same bar; mandatory exit on the 15:10 bar); then the active candidate (expiry,
   then invalidation before trigger on the same bar).
2. The AI writes a new record from the packet, the active record and what fired.
3. The record is applied under fixed rules: stepping down is always allowed; switching to
   the opposite direction is rejected while the active record's invalidation has not
   fired (FLIP_REJECTED); entries pass the fixed limits below.

Fixed limits (never changed by the AI): one paper position at a time, at most 3 entries
a day, decisions only on bars closing 09:30-14:30, no entry while data is stale, stop on
the loss side and target on the profit side, risk 5 pts to 2.5 ATR, and
(reward - 9 pts cost) >= 1.5 x risk. A decision is made a few seconds after its bar
closed, so it fills at the open of the first 5m bar starting AFTER the decision and is
checked again at that price. The decision time is when the AI actually answered (live
wall clock; in replays the cycle time plus the measured latency).
Stops and targets are frozen at entry.

Durability: a cycle is one transaction. Its AI record, events and resulting state are
first written atomically to cycle.json; only then are they published to the ledgers and
state.json, and cycle.json is removed. A crash before cycle.json exists publishes nothing
(the cycle is redone); a crash after it is finished from cycle.json on the next start or
step, never by asking the AI again. Event ids and record keys make publishing idempotent.
Paper only: positions are index-point records; nothing is sent anywhere.
"""

import copy
import json
import os
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from app.utils.durable_artifacts import atomic_json
from app.utils.runtime_status import CallBudget
from research.thesis_desk import ai as desk_ai
from research.thesis_desk.evidence import BAR, COST_POINTS
from research.thesis_desk.record import describe, exit_price, freeze, met

MAX_ENTRIES = 3
FIRST_ENTRY_BAR_END = dtime(9, 30)
LAST_ENTRY_BAR_END = dtime(14, 30)
EXIT_BAR_END = dtime(15, 10)
MIN_RISK = 5.0
MAX_RISK_ATR = 2.5
MIN_REWARD_RISK = 1.5
DEFAULT_MAX_CALLS = 80
MAX_DECISION_LAG = timedelta(seconds=120)
FILL_HEALTH_WINDOW = timedelta(seconds=60)
REFUSALS = ("ENTRY_REJECTED", "CANDIDATE_REJECTED", "FLIP_REJECTED", "PROPOSAL_DOWNGRADED", "ENTRY_UNRESOLVED")   # health must be observed within this time after the fill moment    # an entry decided later than this after its evidence is refused


def _append(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    torn = False
    try:
        with path.open("rb") as existing:
            existing.seek(0, os.SEEK_END)
            if existing.tell():
                existing.seek(-1, os.SEEK_END)
                torn = existing.read(1) != b"\n"
    except FileNotFoundError:
        pass
    with path.open("a", encoding="utf-8") as handle:
        # A crash can leave a fragment without a newline; end it so this document stays whole.
        handle.write(("\n" if torn else "") + json.dumps(document, default=str, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _lines(path):
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue                                  # a torn last line from a crash
    return out


def _end(bar):
    return bar["start"] + BAR


def _sign(direction):
    return 1 if direction == "CALL" else -1


def next_bar_start(moment):
    """Start of the first 5m bar that begins strictly after `moment`."""
    floor = moment.replace(minute=moment.minute - moment.minute % 5, second=0, microsecond=0)
    return floor + BAR


def entry_check(direction, entry, stop, target, atr):
    """None when the plan passes the fixed limits, else the reason it fails."""
    sign = _sign(direction)
    risk, reward = (entry - stop) * sign, (target - entry) * sign
    if risk <= 0:
        return "stop is not on the loss side of entry"
    if reward <= 0:
        return "target is not on the profit side of entry"
    if risk < MIN_RISK:
        return f"risk {risk:.1f} pts is below {MIN_RISK:.0f}"
    if atr and risk > MAX_RISK_ATR * atr:
        return f"risk {risk:.1f} pts is above {MAX_RISK_ATR} ATR ({MAX_RISK_ATR * atr:.1f})"
    if reward - COST_POINTS < MIN_REWARD_RISK * risk:
        return (f"reward after cost {reward - COST_POINTS:.1f} pts is below "
                f"{MIN_REWARD_RISK} x risk {risk:.1f}")
    return None


class Desk:
    def __init__(self, arm, out_dir, transport, config, max_calls=DEFAULT_MAX_CALLS, author=desk_ai.author,
                 clock=None):
        # clock: the live wall clock (decision times are when the AI actually answered). None in
        # replays and tests: the decision time is then the cycle time plus the measured AI latency.
        self.arm, self.out, self.clock = arm, Path(out_dir), clock
        self.transport, self.config, self.max_calls, self._author = transport, config, max_calls, author
        self.out.mkdir(parents=True, exist_ok=True)
        self.state_path, self.txn_path = self.out / "state.json", self.out / "cycle.json"
        self.budget = CallBudget(self.out / "ai_calls.json")
        self._buffer = []
        self._reload_ledgers()
        self._recover()
        self.state = self._load()

    def _load(self):
        if self.state_path.is_file():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            state.setdefault("pending", None)
            return state
        return {"arm": self.arm, "last_as_of": None, "last_bar": None, "active": None, "position": None,
                "pending": None, "entries": 0, "records": 0, "next_id": 1}

    def _reload_ledgers(self):
        self._event_ids = {e.get("id") for e in _lines(self.out / "events.jsonl")}
        self._records = {d.get("as_of"): d for d in _lines(self.out / "records.jsonl")}

    def _event(self, kind, at, **details):
        ref = details.get("record_id") or details.get("position_id") or details.get("id") or ""
        self._buffer.append({"id": f"{kind}|{at}|{ref}", "arm": self.arm, "kind": kind, "at": at, **details})
        if kind in REFUSALS:                          # shown to the AI at its next review, then cleared
            self.state.setdefault("refused", []).append({"kind": kind, "at": at, "reason": details.get("reason")})

    def _commit(self, record_doc):
        transaction = {"events": self._buffer, "record": record_doc, "state": self.state}
        atomic_json(self.txn_path, transaction)       # the decision is durable before anything is published
        self._buffer = []
        self._publish(transaction)

    def _publish(self, transaction):
        for event in transaction["events"]:
            if event["id"] not in self._event_ids:    # idempotent: a recovered cycle adds nothing twice
                _append(self.out / "events.jsonl", event)
                self._event_ids.add(event["id"])
        record_doc = transaction["record"]
        if record_doc is not None and record_doc["as_of"] not in self._records:
            _append(self.out / "records.jsonl", record_doc)
            self._records[record_doc["as_of"]] = record_doc
        atomic_json(self.state_path, transaction["state"])
        self.txn_path.unlink()

    def _recover(self):
        """Finish publishing a cycle that was decided but not fully published."""
        if not self.txn_path.is_file():
            return False
        self._publish(json.loads(self.txn_path.read_text(encoding="utf-8")))
        return True

    # ------------------------------------------------------------------ bar checks

    def _bars_after(self, bars):
        last = self.state["last_bar"]
        return [b for b in bars if last is None or b["start"].isoformat() > last]

    def _exit(self, at, price, reason):
        position = self.state["position"]
        sign = _sign(position["direction"])
        gross = round((price - position["entry"]) * sign, 2)
        self._event("EXIT", at.isoformat(), position_id=position["id"], direction=position["direction"],
                    entry=position["entry"], exit=round(price, 2), reason=reason, gross_points=gross,
                    cost_points=COST_POINTS, net_points=round(gross - COST_POINTS, 2),
                    option_ask_at_decision=position.get("option_ask_at_decision"),
                    record_id=position["record_id"], opened_at=position["opened_at"])
        self.state["position"] = None

    def _check_gap(self, bar):
        """A missing bar while a position is open (or about to fill) makes its outcome unknowable:
        a stop, target or mandatory exit may have fired unseen. The position is closed as
        UNRESOLVED (no result) and the scorer excludes the session."""
        last = self.state["last_bar"]
        if last is None or (self.state["position"] is None and not self.state.get("pending")):
            return
        expected = datetime.fromisoformat(last) + BAR
        if bar["start"] == expected:
            return
        held = self.state["position"] or self.state["pending"]
        self._event("POSITION_UNRESOLVED", bar["start"].isoformat(),
                    position_id=(self.state["position"] or {}).get("id"), record_id=held.get("record_id"),
                    reason=f"bars missing from {expected:%H:%M} to {bar['start']:%H:%M} while held")
        if self.state.get("pending"):
            self.state["entries"] -= 1
        self.state["position"], self.state["pending"] = None, None

    def _check_position(self, bar):
        position = self.state["position"]
        if position is None:
            return
        sign, end = _sign(position["direction"]), _end(bar)
        requested = position.get("exit_after")
        if requested and bar["start"] > datetime.fromisoformat(requested):
            # The review asked to close after this bar's predecessor closed: first price after it.
            self._exit(bar["start"], bar["open"], "THESIS_INVALIDATED_BY_REVIEW")
            return
        stop, target, opening = position["stop"], position["target"], bar["open"]
        if (opening - stop) * sign <= 0:              # opened through the stop: the open is the fill
            self._exit(bar["start"], opening, "STOP_GAP")
        elif (opening - target) * sign >= 0:
            self._exit(bar["start"], opening, "TARGET_GAP")
        elif (bar["low"] <= stop) if sign > 0 else (bar["high"] >= stop):
            self._exit(end, stop, "STOP")             # same-bar stop and target: stop first
        elif (bar["high"] >= target) if sign > 0 else (bar["low"] <= target):
            self._exit(end, target, "TARGET")
        elif end.time() >= EXIT_BAR_END:
            self._exit(end, bar["close"], "TIME_EXIT_15_10")

    def _decided(self, as_of, latency=0.0):
        if self.clock is not None:
            return max(self.clock(), as_of)
        return as_of + timedelta(seconds=latency or 0.0)

    def _try_entry(self, active, bar, packet, how, decided):
        end = _end(bar)
        reason = None
        if packet is None:
            reason = "trigger closed before the current cycle (seen late, e.g. after a restart)"
        elif self.state["position"] is not None or self.state.get("pending"):
            reason = "a paper position is already open or pending"
        elif self.state["entries"] >= MAX_ENTRIES:
            reason = f"{MAX_ENTRIES} entries already today"
        elif not FIRST_ENTRY_BAR_END <= end.time() <= LAST_ENTRY_BAR_END:
            reason = "outside the 09:30-14:30 entry window"
        elif packet.get("entry_blocked_by_data"):
            reason = "data stale or missing: " + "; ".join(packet["missing_or_stale"])
        elif decided - datetime.fromisoformat(packet["as_of"]) > MAX_DECISION_LAG:
            lag = (decided - datetime.fromisoformat(packet["as_of"])).total_seconds()
            reason = f"decided {lag:.0f} s after its evidence (limit {MAX_DECISION_LAG.seconds} s)"
        else:
            atr = packet["structure"].get("atr")
            reason = entry_check(active["direction"], bar["close"], active["stop"], active["target"], atr)
        if reason:
            self._event("ENTRY_REJECTED", end.isoformat(), record_id=active["id"], how=how, reason=reason)
            return False
        leg = packet["options_economics"].get("ce" if active["direction"] == "CALL" else "pe") or {}
        self.state["entries"] += 1
        self.state["pending"] = {"direction": active["direction"], "stop": active["stop"], "target": active["target"],
                                 "invalidation": active["invalidation"], "record_id": active["id"],
                                 "decided_at": decided.isoformat(), "how": how,
                                 "fill_bar": next_bar_start(decided).isoformat(),
                                 "reference_close": round(bar["close"], 2), "atr": packet["structure"].get("atr"),
                                 "option_ask_at_decision": leg.get("ask")}
        self._event("ENTRY_ACCEPTED", end.isoformat(), **self.state["pending"])
        self.state["active"] = None
        return True

    def _note_fill_health(self, packet):
        """Record data health from the first cycle at or just after the fill moment.

        Only evidence available by then decides whether the fill happens; health seen later
        (when the fill bar has closed) never does. No cycle in that window = UNRESOLVED.
        """
        pending = self.state.get("pending")
        if not pending or "fill_health" in pending:
            return
        fill_at, as_of = datetime.fromisoformat(pending["fill_bar"]), datetime.fromisoformat(packet["as_of"])
        if as_of < fill_at:
            return
        # Live: when the desk actually read it (a resumed desk reading an older snapshot is late).
        observed = max(self.clock(), as_of) if self.clock is not None else as_of
        if observed - fill_at > FILL_HEALTH_WINDOW:
            pending["fill_health"] = {"state": "UNKNOWN", "at": packet["as_of"]}
        else:
            pending["fill_health"] = {"state": "BLOCKED" if packet.get("entry_blocked_by_data") else "OK",
                                      "at": packet["as_of"], "missing_or_stale": packet["missing_or_stale"]}

    def _fill(self, bar):
        """Fill a pending entry at the open of the first bar starting after the decision,
        if data health observed at the fill moment was good."""
        pending = self.state.get("pending")
        if not pending:
            return
        at, fill_at = bar["start"].isoformat(), pending["fill_bar"]
        if at < fill_at:
            # A bar that began before the decision: no fill, but the thesis can still break.
            if met(pending["invalidation"], bar):
                self.state["pending"] = None
                self.state["entries"] -= 1
                self._event("ENTRY_CANCELLED", _end(bar).isoformat(), record_id=pending["record_id"],
                            reason="invalidation closed before the fill bar")
            return
        self.state["pending"] = None
        health = pending.get("fill_health") or {"state": "UNKNOWN"}
        if at != fill_at:
            reason = "the bar after the decision was not observed (no late fill)"
        elif health["state"] == "UNKNOWN":
            self.state["entries"] -= 1
            self._event("ENTRY_UNRESOLVED", at, record_id=pending["record_id"],
                        reason="no cycle observed data health at the fill moment (outage)")
            return
        elif health["state"] == "BLOCKED":
            reason = "data stale or missing at the fill moment: " + "; ".join(health["missing_or_stale"])
        else:
            reason = entry_check(pending["direction"], bar["open"], pending["stop"], pending["target"],
                                 pending["atr"])
            reason = reason and f"at the fill price {bar['open']:.2f}: {reason}"
        if reason:
            self.state["entries"] -= 1                # nothing was opened
            self._event("ENTRY_REJECTED", at, record_id=pending["record_id"], how="FILL", reason=reason)
            return
        self.state["position"] = {"id": f"{self.arm}-{bar['start']:%Y%m%d-%H%M}", "direction": pending["direction"],
                                  "entry": round(bar["open"], 2), "stop": pending["stop"],
                                  "target": pending["target"], "opened_at": at, "decided_at": pending["decided_at"],
                                  "record_id": pending["record_id"],
                                  "option_ask_at_decision": pending["option_ask_at_decision"]}
        if pending.get("exit_after"):
            self.state["position"]["exit_after"] = pending["exit_after"]
        self._event("ENTRY", at, how=pending["how"], **self.state["position"])

    def _check_active(self, bar, packet, decided):
        active = self.state["active"]
        if active is None or self.state["position"] is not None or self.state.get("pending"):
            return None
        end = _end(bar)
        if bar["start"].isoformat() <= active["written_bar"]:
            return None                               # only bars that closed after the record
        if end > datetime.fromisoformat(active["expires_at"]):
            # A bar closing after the deadline cannot trigger: expiry is checked first.
            self._event("EXPIRED", end.isoformat(), record_id=active["id"])
            self.state["active"] = None
            return "EXPIRED"
        if met(active["invalidation"], bar):          # same-bar trigger and invalidation: invalidation wins
            self._event("INVALIDATED", end.isoformat(), record_id=active["id"],
                        condition=describe(active["invalidation"]), close=bar["close"])
            self.state["active"] = None
            return "INVALIDATED"
        if met(active["trigger"], bar):
            self._event("TRIGGERED", end.isoformat(), record_id=active["id"],
                        condition=describe(active["trigger"]), close=bar["close"])
            if not self._try_entry(active, bar, packet, "TRIGGER", decided):
                self.state["active"] = None
            return "TRIGGERED"
        if end >= datetime.fromisoformat(active["expires_at"]):
            self._event("EXPIRED", end.isoformat(), record_id=active["id"])
            self.state["active"] = None
            return "EXPIRED"
        return None

    # ------------------------------------------------------------------ AI record

    def _payload(self, packet, fired):
        recent = [{"at": d["as_of"], "thesis": d["record"]["thesis"], "action": d["record"]["action"],
                   "outcome": d.get("outcome")}
                  for d in sorted(self._records.values(), key=lambda d: d.get("as_of") or "")[-3:]
                  if d.get("record")]
        active = self.state["active"]
        # What code refused since the last record (and why), so the next record can do better.
        refused = self.state.get("refused", [])[-5:]
        self.state["refused"] = []
        return {"packet": packet, "fired_since_last_record": fired, "refused_since_last_record": refused,
                "active_record": None if active is None else {
                    k: active[k] for k in ("id", "direction", "thesis", "playbook", "expires_at", "written_at")}
                | {"trigger": describe(active["trigger"]), "invalidation": describe(active["invalidation"]),
                   "stop": active["stop"], "target": active["target"]},
                "open_position": self.state["position"], "pending_entry": self.state.get("pending"),
                "entries_today": self.state["entries"],
                "max_entries": MAX_ENTRIES, "recent_records": recent}

    def _candidate(self, record, packet, as_of):
        levels = packet["levels"]
        trigger, invalidation = freeze(record["trigger"], levels), freeze(record["invalidation"], levels)
        atr = packet["structure"].get("atr")
        reference = trigger and trigger["price"]
        stop = exit_price(record["stop_level"], levels, reference, record["direction"], atr, -1)
        target = exit_price(record["target_level"], levels, reference, record["direction"], atr, +1)
        if None in (trigger, invalidation, stop, target):
            return None
        record_id = f"{self.arm}-{self.state['next_id']}"
        self.state["next_id"] += 1
        bar = packet["structure"]["last_bar"]
        written_bar = datetime.fromisoformat(packet["day"] + "T" + bar["start"] + ":00+05:30").isoformat()
        return {"id": record_id, "direction": record["direction"], "thesis": record["thesis"],
                "playbook": record["playbook"], "trigger": trigger, "invalidation": invalidation,
                "stop": float(stop), "target": float(target), "written_at": as_of.isoformat(),
                "written_bar": written_bar,
                "expires_at": (as_of + timedelta(minutes=record["expiry_minutes"])).isoformat()}

    def _apply(self, record, packet, bars, as_of, decided):
        active, position = self.state["active"], self.state["position"]
        action = record["action"]
        if self.state.get("pending"):
            pending = self.state["pending"]
            if action == "INVALIDATE_CANDIDATE":     # only an explicit invalidation affects an accepted entry
                if decided < datetime.fromisoformat(pending["fill_bar"]):
                    self.state["pending"] = None
                    self.state["entries"] -= 1
                    self._event("ENTRY_CANCELLED", as_of.isoformat(), record_id=pending["record_id"], action=action)
                    return "ENTRY_CANCELLED"
                if not pending.get("exit_after"):
                    # The fill moment has passed: the entry stands and is closed at the first open
                    # after this decision, never erased by later evidence.
                    pending["exit_after"] = decided.isoformat()
                    self._event("EXIT_REQUESTED", as_of.isoformat(), record_id=pending["record_id"])
                    return "DISCRETIONARY_EXIT"
            return "POSITION_HELD"
        if position is not None:
            if action == "INVALIDATE_CANDIDATE" and not position.get("exit_after"):
                # Closed at the first price after this decision, never at a bar already seen.
                position["exit_after"] = decided.isoformat()
                self._event("EXIT_REQUESTED", as_of.isoformat(), position_id=position["id"])
                return "DISCRETIONARY_EXIT"
            return "POSITION_HELD"
        keep = active is not None and record["relation_to_active"] == "KEEP"
        if action == "INVALIDATE_CANDIDATE" or (action == "WAIT" and not keep):
            if active is not None:
                self._event("STOOD_DOWN", as_of.isoformat(), record_id=active["id"], action=action)
                self.state["active"] = None
                return "STOOD_DOWN"
            return "WAIT"
        if keep:
            return "KEPT"                             # still waiting for the code-checked trigger
        if active is not None:
            if record["direction"] != active["direction"]:
                self._event("FLIP_REJECTED", as_of.isoformat(), record_id=active["id"],
                            proposed=record["direction"], reason="active invalidation has not fired")
                return "FLIP_REJECTED"
            if record["relation_to_active"] != "REVISE":
                return "KEPT"
        candidate = self._candidate(record, packet, as_of)
        if candidate is None:
            self._event("CANDIDATE_REJECTED", as_of.isoformat(), reason="a named level is unavailable")
            return "CANDIDATE_REJECTED"
        if bars and met(candidate["invalidation"], bars[-1]):
            self._event("CANDIDATE_REJECTED", as_of.isoformat(), record_id=candidate["id"],
                        reason="its invalidation is already true on the last closed bar")
            return "CANDIDATE_REJECTED"
        if active is not None:
            self._event("REVISED", as_of.isoformat(), record_id=active["id"], replaced_by=candidate["id"])
        self.state["active"] = candidate
        self._event("PREPARED", as_of.isoformat(), record_id=candidate["id"], direction=candidate["direction"],
                    trigger=describe(candidate["trigger"]), invalidation=describe(candidate["invalidation"]),
                    stop=candidate["stop"], target=candidate["target"], expires_at=candidate["expires_at"])
        if action == "PROPOSE_PAPER_ENTRY" and bars:
            if met(candidate["trigger"], bars[-1]):
                self._try_entry(candidate, bars[-1], packet, "PROPOSED", decided)
                return "ENTRY_PROPOSED"
            self._event("PROPOSAL_DOWNGRADED", as_of.isoformat(), record_id=candidate["id"],
                        reason="trigger not met on the last closed bar; kept as a prepared candidate")
        return "PREPARED"

    # ------------------------------------------------------------------ cycle

    def step(self, packet, bars):
        """Process one engine cycle. Returns a short outcome label (for logs and tests).

        All-or-nothing: on any failure the last committed state is restored and the
        exception propagates; the next call retries the same cycle.
        """
        if self._recover():                           # a decided cycle is finished, not redone
            self.state = self._load()
        if self.state["last_as_of"] and packet["as_of"] <= self.state["last_as_of"]:
            return "ALREADY_DONE"
        committed = copy.deepcopy(self.state)
        try:
            return self._cycle(packet, bars)
        except BaseException:
            self.state, self._buffer = committed, []
            self._reload_ledgers()
            raise

    def _cycle(self, packet, bars):
        as_of = datetime.fromisoformat(packet["as_of"])
        fired = []
        seen = self._decided(as_of)                   # code checks happen as soon as the cycle is read
        self._note_fill_health(packet)
        for bar in self._bars_after(bars):
            self._check_gap(bar)
            self._fill(bar)
            self._check_position(bar)
            outcome = self._check_active(bar, packet if bar is bars[-1] else None, seen)
            if outcome:
                fired.append({"bar_end": _end(bar).isoformat(), "event": outcome})
            self.state["last_bar"] = bar["start"].isoformat()
        self.state["last_as_of"] = packet["as_of"]
        late = as_of.time() > EXIT_BAR_END
        if late or not bars or any("snapshot older" in s or "no closed" in s for s in packet["missing_or_stale"]):
            self._commit(None)
            return "NO_REVIEW"
        if self.transport is None:
            self._commit(None)
            return "AI_NOT_CONFIGURED"
        elif self.budget.count >= self.max_calls:
            self._event("BUDGET_EXHAUSTED", as_of.isoformat(), calls=self.budget.count)
            self._commit(None)
            return "BUDGET_EXHAUSTED"
        else:
            payload = self._payload(packet, fired)
            self.budget.reserve()                     # persisted before sending: a restart cannot reset usage
            record, meta = self._author(self.transport, self.config, payload)
            meta = {**meta, "decided_at": self._decided(as_of, meta.get("latency_seconds")).isoformat()}
        decided = datetime.fromisoformat(meta.get("decided_at") or packet["as_of"])
        outcome = "AI_FAILED" if record is None else self._apply(record, packet, bars, as_of, decided)
        self.state["records"] += 1
        self._commit({"arm": self.arm, "as_of": packet["as_of"], "record": record, "meta": meta,
                      "outcome": outcome, "fired": fired, "levels": packet["levels"], "spot": packet["spot"],
                      "missing_or_stale": packet["missing_or_stale"]})
        return outcome
