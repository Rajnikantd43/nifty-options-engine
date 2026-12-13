"""Live reliability envelope, independent of strategy thresholds and replay.

The risk worker owns no new strategy: it invokes the same monitor_price exits.
I/O lanes have bounded admission; a timeout latches entries closed for this run.

P0 2026-10-22 (Codex post-recovery audit PR02/PR03/PR05/PR08):
- a risk-check ATTEMPT (worker liveness) and a SUCCESSFUL check (stop rules
  actually evaluated on fresh valid quotes, or verified flat) are tracked
  separately; health and the entry gate use the successful one;
- a position present when the worker starts (restored) blocks entries until a
  check with fresh underlying and option quotes has evaluated it;
- CLEAN requires drained lanes, no latch, no OPEN position and every position
  transition durably confirmed; otherwise the marker says UNRESOLVED and why;
- an unclean marker must carry a valid timezone-aware start strictly before
  today to be archived; missing/malformed/future markers refuse the start;
- an OPEN position at the end of any earlier day's durable journal blocks
  entries (monitoring continues) until it is listed in
  data/position_reconciliation.json by the owner;
- data/PAUSE_ENTRIES blocks new paper entries without touching monitoring.

Stabilization 2026-10-22 (docs/END_TO_END_ENGINE_STABILIZATION.md):
- PR07 (both policies): the entry guard reads market state with a bound; a busy
  lock is MARKET_STATE_BUSY (refuse), never an unbounded wait under the
  position lock.
- Settings.paper_entry_policy "recoverable" (paper only, owner approval
  required; "strict" is the default and the deployed behaviour):
  * AI: each entry still needs its own fresh, on-time approval (AI_REQUIRED is
    unchanged). A diagnostic review (NO_TRADE candidate) that misses its deadline
    no longer makes AI unavailable for the run. The provider latches off for the
    run after 3 actionable deadline misses in 60 min or a review stuck over
    120 s; auth/quota halts still win. A late answer is discarded.
  * I/O lanes and the log sink are judged by current_fault(): they clear after
    verified recovery (RECOVERY_SECONDS). Position persistence emergencies stay
    sticky.
  * A risk-worker gap while flat holds entries for GAP_HOLD_SECONDS instead of
    for the run; a gap while a position was open still latches for review.
  * The entry gate ignores POSITION_LOCK_BUSY only when the caller itself holds
    the position lock (the commit in progress, with no position open).
  * Transaction protocol (owner-approved 22 Oct): a same-day restart after a
    hard kill is not refused. The durable position journal is restored and
    monitored, paper_trades.csv is reconciled to position_state.csv, HELD
    notices are resolved against the journal, and entries stay closed
    (SAME_DAY_RECOVERY_UNVERIFIED) until the risk worker has verified the
    restored state on fresh data. Ambiguous SENDING notices stay blocking until
    acknowledged in data/position_reconciliation.json ("outbox_acknowledged").
"""
from collections import deque
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import csv
import hashlib
import json
import logging
import re
import sys
import threading
import time
import traceback
import uuid
from app.market_data.models import AIDecision, Candidate, FeedState
from app.broker.upstox import BrokerError
from app.storage.bounded_journal import BoundedJournal
from app.alerts.outbox import OutboxAlerts
from app.utils.deadline_lane import DeadlineLane
from app.utils.durable_artifacts import atomic_json
from app.utils.gap_probe import GapProbe
from app.utils.time_utils import IST, now_ist

LOGGER = logging.getLogger(__name__)
PAUSE_FILE = "PAUSE_ENTRIES"
RECONCILIATION_FILE = "position_reconciliation.json"
RISK_FAULT_FILE = "risk_worker_fault.json"   # rc-.10: durable critical risk-worker fault
RISK_ACK_KEY = "risk_worker_faults_acknowledged"
RECOVERY_SECONDS = 60.0          # recoverable policy: verified-recovery window for I/O faults
GAP_HOLD_SECONDS = 300.0         # recoverable policy: entry hold after a risk-worker gap while flat
AI_MISS_WINDOW_SECONDS = 3600.0
AI_MISS_LIMIT = 3
AI_STUCK_SECONDS = 120.0
NOTIFY_DRAIN_SECONDS = 20.0      # recoverable: shutdown wait for this run's notifications (SMTP ~5 s)


def _policy(settings):
    return getattr(settings, "paper_entry_policy", "strict")


class BoundedAnalyzer:
    def __init__(self, analyzer, timeout, policy="strict"):
        self.target, self.timeout = analyzer, min(timeout, 20)
        self.policy = policy
        self.lane = DeadlineLane("ai-review", 1)
        self.latch = ""                         # recoverable: provider off for the run
        self.actionable_misses = deque()        # monotonic times of entry-review misses
        self.diagnostic_misses = 0
        self.busy_refusals = 0
        self.last_miss = ""

    def __getattr__(self, name):
        return getattr(self.target, name)

    def available(self):
        if self.policy != "recoverable":
            return not self.lane.fault and self.target.available()
        return not self.latch and self.target.available()

    def analyse(self, snapshot, signal):
        unavailable = AIDecision(error="AI_DEADLINE_OR_UNAVAILABLE", available=False)
        if self.policy != "recoverable":
            return self.lane.call(lambda: self.target.analyse(snapshot, signal), self.timeout, unavailable)
        if self.latch:
            return AIDecision(error=self.latch, available=False)
        if not self.lane.idle():
            # One outstanding request at most. The busy review's answer will be
            # discarded; this cycle has no fresh approval, so it cannot enter.
            started = self.lane.active_since
            if started is not None and time.monotonic() - started > AI_STUCK_SECONDS:
                self.latch = "AI_REVIEW_STUCK"
            self.busy_refusals += 1
            return AIDecision(error="AI_PREVIOUS_REVIEW_STILL_RUNNING", available=False)
        result = self.lane.call(lambda: self.target.analyse(snapshot, signal), self.timeout,
                                None, critical=True)
        if result is not None:
            return result
        # Deadline miss: the late answer is never read.
        # A review without a readable candidate counts as an entry review (conservative).
        actionable = getattr(signal, "candidate", None) is not Candidate.NO_TRADE
        self.last_miss = "ACTIONABLE" if actionable else "DIAGNOSTIC"
        if actionable:
            now = time.monotonic()
            self.actionable_misses.append(now)
            while self.actionable_misses and now - self.actionable_misses[0] > AI_MISS_WINDOW_SECONDS:
                self.actionable_misses.popleft()
            if len(self.actionable_misses) >= AI_MISS_LIMIT:
                self.latch = "AI_ACTIONABLE_DEADLINE_MISSES"
        else:
            self.diagnostic_misses += 1
        return unavailable

    def health(self):
        if self.latch:
            return "LATCHED"
        if not self.target.available():
            return "UNAVAILABLE"
        if self.policy != "recoverable":
            return "LATCHED" if self.lane.fault else "HEALTHY"
        if self.actionable_misses or self.diagnostic_misses or not self.lane.idle():
            return "DEGRADED"
        return "HEALTHY"

    def status(self):
        base = self.target.status() if hasattr(self.target, "status") else {}
        return {**base, "policy": self.policy, "health": self.health(), "latch": self.latch,
                "actionable_misses_window": len(self.actionable_misses),
                "diagnostic_misses": self.diagnostic_misses, "busy_refusals": self.busy_refusals,
                "last_miss": self.last_miss, "lane": self.lane.status()}

    def close(self):
        return self.lane.close(1)


def _marker_start(prior):
    """The marker's start as an aware IST datetime, or None when missing/malformed."""
    try:
        started = datetime.fromisoformat(str(prior.get("started_at")))
    except (TypeError, ValueError):
        return None
    return started.astimezone(IST) if started.tzinfo is not None else None


def journal_history(data_path, until):
    """{position_id: [(day, PaperPosition)]} from every dated journal up to and
    including `until`, in time order; plus the days that could not be read."""
    from app.storage.position_codec import decode
    history, unreadable = {}, []
    csv.field_size_limit(10**9)
    for day in sorted(p for p in data_path.iterdir()
                      if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name) and p.name <= until.isoformat()):
        path = day / "position_state.csv"
        if not path.exists():
            continue
        try:
            with open(path, newline="", encoding="utf-8") as handle:
                rows = [(row["position_id"], decode(row["state_json"])) for row in csv.DictReader(handle)]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unreadable.append(day.name)
            continue
        for position_id, position in rows:
            history.setdefault(position_id, []).append((day.name, position))
    return history, unreadable


def validate_reconciliation(data_path, history=None):
    """Owner per-position records in position_reconciliation.json, validated by value.
    The only supported record is {"status": "CLOSED", "evidence": {"day": "YYYY-MM-DD"}}
    and it is valid only when that day's durable position journal holds a CLOSED
    transition for the position and no later journal reopens it. An acknowledgement
    is never proof of closure: anything else (missing, null, empty, malformed, OPEN,
    unsupported or contradicted) is rejected with its reason and grants nothing.
    Returns ({position_id: record}, {position_id: reason})."""
    try:
        document = json.loads((data_path / RECONCILIATION_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError):
        return {}, {"*": "UNREADABLE_RECONCILIATION_FILE"}
    if not isinstance(document, dict):
        return {}, {"*": "MALFORMED_RECONCILIATION_FILE"}
    if history is None:
        history, _ = journal_history(data_path, datetime.max.date())
    valid, invalid = {}, {}
    for key, record in document.items():
        if key in ("outbox_acknowledged", "exit_notice_days_acknowledged", "exit_notices_acknowledged",
                   "outbox_storage_faults_acknowledged", "risk_worker_faults_acknowledged"):
            continue                     # list keys; the storage-fault one is validated on its own
        if not isinstance(record, dict) or not record:
            invalid[key] = "MALFORMED_OR_EMPTY"
            continue
        status = record.get("status")
        if status != "CLOSED":
            invalid[key] = "UNSUPPORTED_STATUS" if status else "MISSING_STATUS"
            continue
        evidence = record.get("evidence")
        day = evidence.get("day") if isinstance(evidence, dict) else None
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            invalid[key] = "MISSING_EVIDENCE"
            continue
        transitions = history.get(key, [])
        closed_there = any(d == day and not p.is_open for d, p in transitions)
        if not closed_there:
            invalid[key] = "EVIDENCE_NOT_IN_JOURNAL"
            continue
        if transitions and transitions[-1][1].is_open:
            invalid[key] = "CONTRADICTED_BY_LATER_OPEN"
            continue
        valid[key] = record
    return valid, invalid


def prior_open_states(data_path, today):
    """Positions whose newest durable transition, across all journals in time order,
    is OPEN on an earlier day: {"day:position_id": PaperPosition}, plus problems.
    A later journal's CLOSED transition resolves a position (authoritative evidence);
    an owner record never does."""
    if not data_path.is_dir():
        return {}, []
    history, unreadable = journal_history(data_path, today)
    found = {}
    for position_id, transitions in history.items():
        day, position = transitions[-1]
        if position.is_open and day < today.isoformat():
            found[f"{day}:{position_id}"] = position
    return found, [f"{d}:UNREADABLE_POSITION_STATE" for d in unreadable if d < today.isoformat()]


def prior_open_positions(data_path, today):
    """Positions whose newest durable state on an earlier day is OPEN (read-only)."""
    found, problems = prior_open_states(data_path, today)
    return sorted(found) + problems


def _decoded_states(store):
    from app.storage.position_codec import decode
    return [decode(row["state_json"]) for row in store.read("position_state.csv")]


def transition_committed(store, commit):
    """Is this exact position transition in today's durable position journal?
    True/False from the file; None when it cannot be read (never guessed)."""
    try:
        states = _decoded_states(store)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return any(p.position_id == commit.get("position_id") and p.is_open == commit.get("is_open")
               and p.remaining_quantity == commit.get("remaining_quantity") for p in states)


EXIT_LOOKBACK_DAYS = 10   # calendar days always re-scanned for owed exit notices (weekend + long holiday)


def _day_integrity(folder):
    """(positions, problem, open_unverified) for one day. The position journal must
    account for every position in the durable trade ledger: a ledger with rows and
    a missing, empty or unreadable journal, a ledger position absent from the
    journal, or a ledger CLOSED that the journal still holds OPEN is a problem
    (never guessed). `open_unverified` lists ledger positions whose latest ledger
    status is OPEN but which the journal cannot verify: possible live exposure,
    never assumed FLAT and never cleared by a day acknowledgement."""
    from app.storage.position_codec import decode
    csv.field_size_limit(10**9)
    ledger = []
    trades = folder / "paper_trades.csv"
    if trades.exists():
        try:
            with open(trades, newline="", encoding="utf-8") as handle:
                ledger = [(row["position_id"], row.get("status")) for row in csv.DictReader(handle)]
        except (OSError, ValueError, KeyError, TypeError):
            return [], "LEDGER_UNREADABLE", ["UNKNOWN_LEDGER_POSITIONS"]
    status = dict(ledger)                       # last ledger row per position wins
    ledger_open = sorted(pid for pid, last in status.items() if last != "CLOSED")
    path = folder / "position_state.csv"
    if not path.exists():
        return [], ("JOURNAL_MISSING" if ledger else None), ledger_open
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            states = [decode(row["state_json"]) for row in csv.DictReader(handle)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [], "JOURNAL_UNREADABLE", ledger_open
    if ledger and not states:
        return states, "JOURNAL_EMPTY", ledger_open
    latest = {p.position_id: p for p in states}
    unverified = [pid for pid in ledger_open if pid not in latest]
    for position_id, last in status.items():
        if position_id not in latest:
            return states, "LEDGER_POSITION_NOT_IN_JOURNAL", unverified
        if last == "CLOSED" and latest[position_id].is_open:
            return states, "LEDGER_CLOSED_JOURNAL_OPEN", unverified
    return states, None, []


def closing_transitions(data_path, today, days=EXIT_LOOKBACK_DAYS, since=None, extra_days=()):
    """Owed exit notices from the durable position journals of `today`, the previous
    `days` calendar days, every day after `since` (the last fully checked day, from
    the durable obligation index) and every `extra_days` day (days still UNRESOLVED
    in the index, of any age), so no day is skipped however long the gap.

    Returns {"window": [day], "exits": [(day, commit, position)], "unreadable": [day],
    "reasons": {day: problem}, "open_unverified": {day: [position_id]}}. A day
    without a folder or journal and without trades had no session and owes nothing."""
    first = today - timedelta(days=days)
    if since:
        first = min(first, datetime.fromisoformat(since).date() + timedelta(days=1))
    names = set()
    day = first
    while day <= today:
        names.add(day.isoformat())
        day += timedelta(days=1)
    names.update(d for d in extra_days if d <= today.isoformat())
    window, exits, reasons, open_unverified, seen = [], [], {}, {}, set()
    for name in sorted(names):
        window.append(name)
        states, problem, unverified = _day_integrity(data_path / name)
        if problem:
            reasons[name] = problem
        if unverified:
            open_unverified[name] = unverified
        for p in states:
            if p.is_open and p.remaining_quantity >= p.quantity:
                continue                          # entry or stop update, not an exit
            key = (p.position_id, p.is_open, p.remaining_quantity)
            if key not in seen:
                seen.add(key)
                exits.append((name, {"position_id": p.position_id, "is_open": p.is_open,
                                     "remaining_quantity": p.remaining_quantity}, p))
    return {"window": window, "exits": exits, "unreadable": sorted(reasons), "reasons": reasons,
            "open_unverified": open_unverified}


def _reconciled_positions(data_path):
    """Position ids with a VALID owner closure record (validate_reconciliation)."""
    return list(validate_reconciliation(data_path)[0])


def _acknowledged_exit_days(data_path):
    """Owner reconciliation (position_reconciliation.json): days whose journal problem
    was reviewed ("exit_notice_days_acknowledged") and individual exit notices
    resolved by hand ("exit_notices_acknowledged", obligation ids)."""
    try:
        document = json.loads((data_path / RECONCILIATION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if not isinstance(document, dict):
        return [], []
    return ([str(d) for d in document.get("exit_notice_days_acknowledged", [])],
            [str(i) for i in document.get("exit_notices_acknowledged", [])])


def reconcile_trade_rows(runner):
    """position_state.csv is written first and is authoritative (journal.recover).
    A hard kill between its append and the paper_trades.csv append leaves the
    human-readable ledger one transition behind; append the missing row (append
    only, idempotent: re-running finds them equal)."""
    from app.storage.journal import paper_trade_row
    store = runner.store
    try:
        latest_state = {p.position_id: p for p in _decoded_states(store)}
        latest_row = {row.get("position_id"): row for row in store.read("paper_trades.csv")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ["UNREADABLE"]
    fixed = []
    for position_id, position in latest_state.items():
        status = "OPEN" if position.is_open else "CLOSED"
        if (latest_row.get(position_id) or {}).get("status") != status:
            if store.append_one("paper_trades.csv", paper_trade_row(position)):
                fixed.append(f"{position_id}:{status}")
    if fixed:
        runner.journal.write_event("WARNING", "live_safety", "paper_trades reconciled to position_state",
                                   ", ".join(fixed))
    return fixed


def _acknowledged_outbox(data_path):
    try:
        document = json.loads((data_path / RECONCILIATION_FILE).read_text(encoding="utf-8"))
        return [str(i) for i in document.get("outbox_acknowledged", [])] if isinstance(document, dict) else []
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []


FAULT_ACK_KEY = "outbox_storage_faults_acknowledged"


def _acknowledged_storage_faults(data_path):
    """rc-.9: owner acknowledgements of outbox storage-fault episodes, by exact id.
    Returns (ids, problem). Anything but a list of episode ids is MALFORMED and
    acknowledges nothing; the outbox accepts an id only for that same episode."""
    try:
        document = json.loads((data_path / RECONCILIATION_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError):
        return [], ""                    # reported by validate_reconciliation ("*")
    if not isinstance(document, dict) or FAULT_ACK_KEY not in document:
        return [], ""
    value = document[FAULT_ACK_KEY]
    if not isinstance(value, list) or not value or not all(
            isinstance(i, str) and re.fullmatch(r"osf-[0-9a-z-]{4,64}", i) for i in value):
        return [], "MALFORMED"
    return list(value), ""


def _acknowledged_risk_faults(data_path):
    """rc-.10: owner acknowledgements of risk-worker faults, by exact id. Anything but a
    list of fault ids is MALFORMED and acknowledges nothing. Returns (ids, problem)."""
    try:
        document = json.loads((data_path / RECONCILIATION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ""                    # missing: nothing; unreadable: validate_reconciliation ("*")
    if not isinstance(document, dict) or RISK_ACK_KEY not in document:
        return [], ""
    value = document[RISK_ACK_KEY]
    if not isinstance(value, list) or not value or not all(
            isinstance(i, str) and re.fullmatch(r"rwf-[0-9a-z-]{4,64}", i) for i in value):
        return [], "MALFORMED"
    return list(value), ""


def operational_health(monitor, journal_healthy, heartbeat):
    """rc-.9 (OF3): overall operational health from the same snapshot every reader
    uses (runtime status -> watcher and dashboard). The risk monitor's own `healthy`
    stays exposure/stop health only; the outbox and storage are separate subsystems."""
    if not monitor:
        return {"healthy": None, "unhealthy": [], "subsystems": {}}
    outbox = monitor.get("outbox") or {}
    fault = outbox.get("storage_fault") or {}
    risk_fault = monitor.get("risk_worker_fault") or {}
    fault_open = fault.get("state") == "OPEN"
    outbox_ok = bool(outbox.get("healthy"))
    journal_lane = monitor.get("journal") or {}
    persistence = monitor.get("persistence") or {}
    subsystems = {
        "position_risk": {"healthy": bool(monitor.get("healthy")),
                          "state": "FAULTED" if risk_fault.get("state") == "OPEN" else monitor.get("monitoring"),
                          "cause": "" if monitor.get("healthy") else str(monitor.get("reason") or ""),
                          "fault": risk_fault.get("id") if risk_fault.get("state") == "OPEN" else None},
        "journal": {"healthy": bool(journal_healthy),
                    "state": ("EMERGENCY" if persistence.get("emergency") else
                              "HEALTHY" if journal_healthy else "DEGRADED"),
                    "cause": "" if journal_healthy else str(persistence.get("emergency") or journal_lane.get("fault")
                                                            or "UNHEALTHY"),
                    "lane_fault": journal_lane.get("fault", "")},
        "outbox": {"healthy": outbox_ok,
                   "state": "FAULTED" if fault_open else "HEALTHY" if outbox_ok else "DEGRADED",
                   "cause": "" if outbox_ok else str(outbox.get("current_fault") or
                                                     ("OUTBOX_STORAGE_FAULT_UNRECORDED"
                                                      if outbox.get("storage_fault_recorded") is False else "UNHEALTHY")),
                   "episode": fault.get("id") if fault_open else None,
                   "since": fault.get("opened_at") if fault_open else None,
                   "causes": fault.get("causes", {}) if fault_open else {},
                   "lost": len(fault.get("lost") or []) if fault_open else 0,
                   "unstored": len(fault.get("unpersisted") or []) if fault_open else 0},
        "heartbeat": {"healthy": bool((heartbeat or {}).get("healthy", True)),
                      "state": "HEALTHY" if (heartbeat or {}).get("healthy", True) else "DEGRADED",
                      "cause": "" if (heartbeat or {}).get("healthy", True) else "HEARTBEAT_WRITER_UNHEALTHY"},
    }
    unhealthy = [name for name, part in subsystems.items() if not part["healthy"]]
    return {"healthy": not unhealthy, "unhealthy": unhealthy, "subsystems": subsystems}


class LiveSafety:
    def __init__(self, runner, interval=.2):
        self.runner, self.interval = runner, interval
        self.stop = threading.Event()
        self.last_attempt = None        # monotonic: monitor call completed (worker alive)
        self.last_check = None          # monotonic: stop rules evaluated on fresh data, or flat
        self.last_success_at = None     # wall clock of last_check
        self.last_stop_evaluation_at = None
        self.stop_evaluations = 0
        self.last_duration = 0
        self.max_interval = 0
        self.reason = "STARTING"
        self.latched = ""
        self.checked = 0                # attempts
        self.entries_paused = False
        self._controls_seen = time.monotonic()
        self._emergency_sent = False
        self.policy = _policy(runner.settings)
        self.recovery = RECOVERY_SECONDS if self.policy == "recoverable" else None
        self.gap_hold_until = 0.0       # monotonic; recoverable policy only
        self.gaps = []                  # recent risk-worker gaps over 2 s (observability)
        self.io_block = None            # latest CRITICAL_IO_UNHEALTHY attribution (observability)
        # 24 Oct gap diagnostics: loop iterations and position-lock refusals, so a
        # gap can be told apart as lock contention (iterations kept running) or a
        # starved/frozen process (they did not). Never gates anything.
        self.iterations = 0
        self.lock_busy = 0
        self._mark = (0, 0)             # (iterations, lock_busy) at the last completed check
        data = runner.settings.storage.data_path()
        self.marker = data / "safety_session.json"
        self.pause_file = data / PAUSE_FILE
        # rc-.10: durable critical risk-worker fault (RW2-RW6).
        self.risk_fault_path = data / RISK_FAULT_FILE
        self.risk_lock = threading.Lock()
        self.risk_fault = None
        self.risk_version = self.risk_recorded = 0
        self.risk_fault_lane = DeadlineLane("risk-fault-record", 2)
        self.started_at = None
        marker_risk = None
        self.prior_session = None
        self.startup_blocks = []
        self.same_day_recovery = False
        self.same_day_verified = False
        self.journal_reconciled = []
        today = now_ist().date()
        marker_fault = None
        if self.marker.exists():
            try:
                prior = json.loads(self.marker.read_text())
                if not isinstance(prior, dict):
                    raise ValueError("marker is not an object")
            except (OSError, ValueError):
                raise BrokerError("Safety marker is unreadable: reconcile position and outbox records before restarting.") from None
            # rc-.9: the marker's copy of an OPEN outbox storage-fault episode (OF5).
            marker_fault = prior.get("outbox_storage_fault")
            marker_risk = prior.get("risk_worker_fault")
            if prior.get("state") != "CLEAN":
                started = _marker_start(prior)
                same_day = started is not None and started.date() == today
                if same_day and self.policy == "recoverable":
                    # Hard kill or unclean stop earlier today: recover, do not refuse.
                    # Refusing would leave a durable OPEN position unmonitored.
                    archive = self.marker.with_name(f"safety_session.unclean-{today}-{int(time.time())}.json")
                    self.marker.replace(archive)
                    self.same_day_recovery = True
                    self.prior_session = {"state": prior.get("state"), "day": today.isoformat(),
                                          "archived_as": archive.name, "same_day_recovery": True,
                                          "reasons": prior.get("reasons"),
                                          "open_position_id": prior.get("open_position_id")}
                    runner.journal.write_event("WARNING", "live_safety", "same-day recovery after unclean stop",
                                               json.dumps(self.prior_session))
                elif started is None or started.date() >= today:
                    # Same-day restart after a crash/unclean stop, or a marker whose
                    # date cannot be proven earlier (missing, malformed, future):
                    # a paper position or an ambiguous alert may be open.
                    raise BrokerError("Prior safety session did not drain: reconcile position and outbox records before restarting.")
                else:
                    day = started.date().isoformat()
                    # Recovery 2026-10-21: an earlier day's unclean marker no longer blocks
                    # every later morning start. It is kept as evidence and reported.
                    archive = self.marker.with_name(f"safety_session.unclean-{day}-{int(time.time())}.json")
                    self.marker.replace(archive)
                    self.prior_session = {"state": prior.get("state"), "day": day, "archived_as": archive.name,
                                          "reasons": prior.get("reasons"), "open_position_id": prior.get("open_position_id")}
                    runner.journal.write_event("WARNING", "live_safety", "previous session not clean",
                                               json.dumps(self.prior_session))
                    self.prior_session["exposure_unresolved"] = prior.get("exposure_unresolved")
                    # A marker without the field (older writer) is treated as exposure.
                    if prior.get("state") == "UNRESOLVED" and prior.get("exposure_unresolved", True) is not False:
                        self.startup_blocks.append("PRIOR_SESSION_UNRESOLVED")
        if self.policy == "recoverable":
            self.journal_reconciled = reconcile_trade_rows(runner)
        open_states, problems = prior_open_states(data, today)
        unresolved = sorted(open_states) + problems
        self.invalid_reconciliation = validate_reconciliation(data)[1]
        acknowledged_faults, ack_problem = _acknowledged_storage_faults(data)
        if ack_problem:
            self.invalid_reconciliation[FAULT_ACK_KEY] = ack_problem
        risk_acks, risk_ack_problem = _acknowledged_risk_faults(data)
        if risk_ack_problem:
            self.invalid_reconciliation[RISK_ACK_KEY] = risk_ack_problem
        self._load_risk_fault(marker_risk, risk_acks)
        if self.invalid_reconciliation:
            runner.journal.write_event("ERROR", "live_safety", "position reconciliation record rejected",
                                       json.dumps(self.invalid_reconciliation))
        self.restored_prior_position = None
        if unresolved:
            # Never closed or invented here: monitoring runs, entries stay closed.
            self.startup_blocks.append("PRIOR_DAY_POSITION_UNRESOLVED")
            self.prior_open_positions = unresolved
            runner.journal.write_event("ERROR", "live_safety", "earlier-day position still OPEN in journal",
                                       ", ".join(unresolved))
            # 24 Oct: a single verified OPEN position is re-adopted so the risk worker
            # monitors it (verified only on fresh, contract-matched quotes); it is
            # closed only by the existing exit rules, writing a durable CLOSED.
            if runner.engine.position is None and len(open_states) == 1 and not problems:
                (key, position), = open_states.items()
                runner.engine.restore_position(position)
                self.restored_prior_position = key
                runner.journal.write_event("WARNING", "live_safety", "earlier-day OPEN position restored for monitoring", key)
        else:
            self.prior_open_positions = []
        position = runner.engine.position
        self.restored_position_id = position.position_id if position is not None and position.is_open else None
        self._held_last = self.restored_position_id is not None
        self.started_at = now_ist().isoformat()
        atomic_json(self.marker, {"state": "ARMED", "started_at": self.started_at})
        self.refresh_controls()
        self.io = DeadlineLane("cycle-external", 1)
        self.reports = DeadlineLane("cycle-reports", 2)
        from app.utils.bounded_logging import BoundedLogging
        self.logging = BoundedLogging()
        runner.journal = BoundedJournal(runner.journal, self.recovery)
        runner.engine.journal = runner.journal
        runner.store = runner.journal.store
        runner.alerts = OutboxAlerts(runner.alerts, runner.settings.storage.data_path() / "alert_outbox",
                                     policy=self.policy, recovery=self.recovery,
                                     committed=lambda commit: transition_committed(runner.store, commit),
                                     acknowledged=_acknowledged_outbox(data),
                                     exits=lambda since=None, extra=(): closing_transitions(
                                         data, now_ist().date(), since=since, extra_days=extra),
                                     reconciled_positions=_reconciled_positions(data),
                                     acknowledged_days=_acknowledged_exit_days(data)[0],
                                     acknowledged_exits=_acknowledged_exit_days(data)[1],
                                     today=lambda: now_ist().date(),
                                     acknowledged_faults=acknowledged_faults, marker_fault=marker_fault)
        runner.engine.alerts = runner.alerts
        fault = runner.alerts.storage_fault if hasattr(runner.alerts, "storage_fault_open") else None
        if fault and fault.get("state") == "OPEN":
            runner.journal.write_event("ERROR", "live_safety", "outbox storage fault carried over from an earlier run",
                                       json.dumps({k: fault.get(k) for k in ("id", "first_cause", "lost", "restarts")}))
        # 24 Oct: a trade ledger OPEN position that no position journal verifies is
        # possible exposure that cannot be monitored: entries stay closed until the
        # owner reconciles that position (never assumed FLAT, never acknowledged away).
        ledger_open = getattr(runner.alerts, "exit_reconciliation", {}).get("open_unverified")
        if ledger_open:
            self.startup_blocks.append("LEDGER_OPEN_POSITION_UNVERIFIED")
            runner.journal.write_event("ERROR", "live_safety", "ledger OPEN position not in any position journal",
                                       json.dumps(ledger_open))
        runner.analyzer = BoundedAnalyzer(runner.analyzer, runner.settings.ai.timeout_seconds, self.policy)
        runner.engine.analyzer = runner.analyzer
        runner.engine.entry_guard = self.entry_blocks
        runner.engine.monitor_guard = self.monitor_blocks
        runner.live_safety = self
        self.probe = GapProbe(runner.settings.storage.log_path(), self._stale_seconds, self._probe_context)
        self.worker = threading.Thread(target=self._run, name="position-risk", daemon=True)
        self.worker.start()
        self.controls = threading.Thread(target=self._poll_controls, name="operator-controls", daemon=True)
        self.controls.start()

    # ------------------------------------------------------------ operator controls
    def refresh_controls(self):
        """File I/O for owner controls: never on the risk worker or the main loop."""
        try:
            self.entries_paused = self.pause_file.exists()
        except OSError:
            self.entries_paused = True          # cannot read the control: fail closed
        self._controls_seen = time.monotonic()

    def _poll_controls(self):
        while not self.stop.wait(1):
            self.refresh_controls()

    def _persistence(self):
        journal = self.runner.journal
        return journal.persistence_status() if hasattr(journal, "persistence_status") else {}

    def emergency_notice(self):
        """One alert per run when a position transition could not be made durable."""
        code = getattr(self.runner.journal, "emergency", "")
        if not code or self._emergency_sent:
            return None
        self._emergency_sent = True
        detail = json.dumps(self._persistence(), default=str)
        return (f"OPS EMERGENCY: paper position persistence {code}",
                "A paper position transition was not durably recorded. Entries are closed for this run "
                "and the session cannot be marked CLEAN. Reconcile data/<day>/position_state.csv before "
                f"restarting.\n\n{detail}")

    # ------------------------------------------------------------------ gates
    def entry_blocks(self, snapshot):
        r = self.runner
        now = now_ist()
        reasons = list(self.startup_blocks)
        if self.same_day_recovery and not self.same_day_verified:
            reasons.append("SAME_DAY_RECOVERY_UNVERIFIED")
        if self.journal_reconciled == ["UNREADABLE"]:
            reasons.append("POSITION_JOURNAL_UNREADABLE")
        if self.entries_paused:
            reasons.append("OPERATOR_ENTRY_PAUSE")
        if time.monotonic() - self._controls_seen > 5:
            reasons.append("OPERATOR_CONTROLS_UNREADABLE")      # poller stuck on a hung disk
        if self.latched:
            reasons.append(self.latched)
        recoverable = self.policy == "recoverable"
        if self.reason != "OK" and not (recoverable and self.reason == "POSITION_LOCK_BUSY"
                                        and self._caller_holds_position_lock()):
            reasons.append(self.reason)
        if recoverable and time.monotonic() < self.gap_hold_until:
            reasons.append("POSITION_MONITOR_GAP_RECENT")
        if not self.worker.is_alive():
            reasons.append("POSITION_MONITOR_WORKER_DEAD")
        if self.risk_fault_open():
            reasons.append("RISK_WORKER_FAULT_UNRESOLVED")       # rc-.10 (RW4): durable, owner-resolved
        if self.last_check is None or time.monotonic() - self.last_check > 2:
            reasons.append("POSITION_MONITOR_NOT_RESPONSIVE")
        if self.restored_position_id:
            reasons.append("RESTORED_POSITION_MONITORING_UNVERIFIED")
        if getattr(r.journal, "emergency", ""):
            reasons.append("POSITION_PERSISTENCE_EMERGENCY")
        if hasattr(r.journal, "unresolved") and r.journal.unresolved():
            reasons.append("POSITION_PERSISTENCE_UNCONFIRMED")
        if recoverable:
            io_bad = (self.io.current_fault(self.recovery) or self.logging.current_fault(self.recovery))
        else:
            io_bad = self.io.fault or not self.logging.status()["healthy"]
        if not r.journal.healthy or not r.alerts.healthy() or io_bad:
            reasons.append("CRITICAL_IO_UNHEALTHY")
            # 24 Oct: which lane closed entries (23 Oct could not be attributed).
            lane = getattr(r.journal, "lane", None)
            current = getattr(r.alerts, "current_fault", None)
            self.io_block = {"at": now_ist().isoformat(),
                             "journal": "" if r.journal.healthy else
                             (getattr(r.journal, "emergency", "") or (lane.current_fault(self.recovery) if lane else "")
                              or "UNHEALTHY"),
                             "outbox": "" if r.alerts.healthy() else ((current() if current else "") or "UNHEALTHY"),
                             "safety_io": io_bad or ""}
            LOGGER.warning("Entry closed by CRITICAL_IO_UNHEALTHY: %s", json.dumps(self.io_block))
        # rc-.9 (OF4): a durable outbox storage-fault episode, named on its own.
        storage_fault_open = getattr(r.alerts, "storage_fault_open", None)
        if storage_fault_open is not None and storage_fault_open():
            reasons.append("OUTBOX_STORAGE_FAULT_UNRESOLVED")
        if not 0 <= (now - snapshot.timestamp).total_seconds() <= r.settings.feed.stale_seconds:
            reasons.append("STALE_DECISION_PROPOSAL")
        if snapshot.option_chain is None or not 0 <= (now - snapshot.option_chain.fetched_at).total_seconds() <= r.settings.feed.option_chain_stale_seconds:
            reasons.append("OPTION_CHAIN_UNAVAILABLE_AT_COMMIT")
        if not r.feed or r.feed.state is not FeedState.CONNECTED:
            reasons.append("FEED_NOT_CONNECTED")
        # PR07: bounded reads; this runs while the caller holds the position lock.
        tick = r.state.latest_tick(r.settings.instruments.underlying_key, timeout=.05)
        candles = r.state.closed_candles_1m(timeout=.05)
        if candles is None:
            reasons.append("MARKET_STATE_BUSY")
            candles = ()
        if tick is None or not 0 <= (now - tick.timestamp).total_seconds() <= r.settings.feed.stale_seconds:
            reasons.append("CRITICAL_QUOTE_UNAVAILABLE")
        # Reconnect does not reconstruct missing bars. Require a complete last
        # five minutes of closed regular-session 1m observations, no forward fill.
        minute = now.replace(second=0, microsecond=0)
        expected = {minute - timedelta(minutes=i) for i in range(1, 6)
                    if (minute - timedelta(minutes=i)).strftime("%H:%M") >= "09:15"}
        actual = {c.start for c in candles if c.closed}
        if not expected.issubset(actual):
            reasons.append("RECENT_MINUTE_CANDLE_GAP")
        return reasons

    def _caller_holds_position_lock(self):
        owned = getattr(self.runner.engine.position_lock, "_is_owned", None)
        position = self.runner.engine.position
        return bool(owned and owned()) and (position is None or not position.is_open)

    def monitor_blocks(self, snapshot):
        """Delayed cycle snapshots cannot compete with current tick-based exits."""
        r, now = self.runner, now_ist()
        if not r.feed or r.feed.state is not FeedState.CONNECTED:
            return ["FEED_UNAVAILABLE_POSITION_PRESERVED"]
        if not 0 <= (now - snapshot.timestamp).total_seconds() <= r.settings.feed.stale_seconds:
            return ["STALE_CYCLE_POSITION_PRESERVED"]
        chain = snapshot.option_chain
        if chain and not 0 <= (now - chain.fetched_at).total_seconds() <= r.settings.feed.option_chain_stale_seconds:
            return ["STALE_CHAIN_POSITION_PRESERVED"]
        return []

    # ------------------------------------------------------------------ worker
    def _run(self):
        """rc-.10 (26 Oct crash): an unexpected error in an iteration is a persisted
        critical fault (RISK_WORKER_EXCEPTION), never the end of the thread, so an
        OPEN position's stops keep being evaluated. A thread that dies anyway
        (BaseException) records RISK_WORKER_DIED on its way out."""
        engine = self.runner.engine
        try:
            while not self.stop.is_set():
                started = time.monotonic()
                try:
                    self._iteration(engine, started)
                except Exception as error:
                    self._risk_fault("RISK_WORKER_EXCEPTION", error)
                self.last_duration = time.monotonic() - started
                self.stop.wait(self.interval)
        finally:
            if not self.stop.is_set():
                self._risk_fault("RISK_WORKER_DIED", sys.exc_info()[1])

    def _gap_evidence(self, start, end):
        try:
            return self.probe.window(start, end)
        except Exception as error:                    # diagnostics never stop this thread
            return {"probe_error": type(error).__name__}

    def _iteration(self, engine, started):
            self.iterations += 1
            if self.last_attempt is not None:
                gap = started - self.last_attempt
                self.max_interval = max(self.max_interval, gap)
                if gap > 2:
                    now_position = engine.position
                    held_now = now_position is not None and now_position.is_open
                    flat = not self._held_last and not held_now
                    evidence = {"iterations_in_gap": self.iterations - self._mark[0] - 1,
                                "lock_busy_in_gap": self.lock_busy - self._mark[1],
                                **self._gap_evidence(self.last_attempt, started)}
                    self.gaps = (self.gaps + [{"at": now_ist().isoformat(), "seconds": round(gap, 2),
                                               "flat": flat, **evidence}])[-20:]
                    LOGGER.warning("Risk worker gap %.2fs (flat=%s): %s", gap, flat, json.dumps(evidence))
                    if self.policy == "recoverable" and flat:
                        # No exposure existed across the gap: hold entries, do not
                        # require a restart. Exposure during a gap still latches.
                        self.gap_hold_until = started + GAP_HOLD_SECONDS
                    else:
                        self.latched = "POSITION_MONITOR_GAP_REQUIRES_REVIEW"
            acquired = engine.position_lock.acquire(timeout=.02)
            if not acquired:
                self.lock_busy += 1
                self.reason = "POSITION_LOCK_BUSY"
            else:
                try:
                    position = engine.position
                    held = position is not None and position.is_open
                    self.runner._risk_evaluated = None
                    self.runner.monitor_position()
                    self.reason = getattr(self.runner, "_risk_data_reason", "OK")
                    evaluated = self.runner._risk_evaluated is True
                    self.last_attempt = time.monotonic()
                    self._mark = (self.iterations, self.lock_busy)
                    after = engine.position
                    self._held_last = held or (after is not None and after.is_open)
                    self.checked += 1
                    if evaluated:
                        self.last_check = self.last_attempt
                        self.last_success_at = now_ist()
                        if held:
                            self.stop_evaluations += 1
                            self.last_stop_evaluation_at = self.last_success_at
                    if self.restored_position_id:
                        current = engine.position
                        if (current is None or not current.is_open
                                or current.position_id != self.restored_position_id
                                or (evaluated and self.reason == "OK")):
                            self.restored_position_id = None
                    if (self.same_day_recovery and not self.same_day_verified and evaluated
                            and self.reason == "OK" and not self.restored_position_id):
                        # Restored state verified on fresh data (stops evaluated, or flat).
                        self.same_day_verified = True
                except Exception as error:
                    self.latched = "POSITION_MONITOR_FAILED"
                    self._risk_fault("POSITION_MONITOR_FAILED", error)
                finally:
                    engine.position_lock.release()

    # ------------------------------------------------- durable risk-worker fault
    def _risk_fault(self, cause, error=None):
        """RW2/RW3: latch, persist and log a critical risk-worker fault. Never cleared
        within the run; only the owner resolves it at a later start (RW6)."""
        try:
            with self.risk_lock:
                fault = self.risk_fault
                if fault is None or fault.get("state") != "OPEN":
                    try:
                        seen = self.exposure()
                    except Exception:
                        seen = {"state": "UNKNOWN", "positions": []}
                    fault = {"version": 1, "id": "rwf-" + uuid.uuid4().hex[:16], "state": "OPEN",
                             "cause": cause, "first_at": now_ist().isoformat(), "events": 0, "causes": {},
                             "exposure_at_fault": {"state": seen.get("state"), "positions": seen.get("positions", [])},
                             "session_started_at": self.started_at, "carried_over": False,
                             "previous": fault.get("id") if fault else None}
                    self.risk_fault = fault
                fault["events"] += 1
                fault["causes"][cause] = fault["causes"].get(cause, 0) + 1
                fault["last_cause"], fault["last_at"] = cause, now_ist().isoformat()
                if error is not None:
                    fault["exception"] = f"{type(error).__name__}: {error}"[:300]
                    frames = traceback.extract_tb(error.__traceback__)[-3:]
                    fault["where"] = [f"{f.filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{f.lineno} {f.name}" for f in frames]
                self.risk_version += 1
            if not self.latched:
                self.latched = cause
            LOGGER.error("CRITICAL risk-worker fault %s (%s): %s", fault["id"], cause, fault.get("exception", ""))
            self._record_risk_fault(.05)
        except Exception:
            self.latched = self.latched or cause
            LOGGER.exception("Could not record the risk-worker fault (%s)", cause)

    def risk_fault_open(self):
        fault = self.risk_fault
        return bool(fault and fault.get("state") == "OPEN")

    def _risk_snapshot(self):
        with self.risk_lock:
            return deepcopy(self.risk_fault)

    def _record_risk_fault(self, wait=.05):
        """RW6: through its own lane, at most `wait` s of the caller; a version counts
        as durable only when its own write completes (retried from status())."""
        if self.risk_version == self.risk_recorded or not self.risk_fault_lane.idle():
            return
        with self.risk_lock:
            snapshot, version = deepcopy(self.risk_fault), self.risk_version

        def write():
            atomic_json(self.risk_fault_path, snapshot)
            with self.risk_lock:
                self.risk_recorded = max(self.risk_recorded, version)
            return True
        self.risk_fault_lane.call(write, wait, None, critical=True, background=True, missed="MISSED")

    def _load_risk_fault(self, marker_risk, acknowledged):
        """RW6: carry an OPEN fault (file, else the close-marker copy) into this start.
        An unreadable record fails closed with a stable id; only the owner's exact id
        resolves one. Runs in __init__, before the worker starts."""
        record = None
        try:
            if self.risk_fault_path.exists():
                raw = self.risk_fault_path.read_bytes()
                try:
                    record = json.loads(raw.decode("utf-8"))
                    if (not isinstance(record, dict) or record.get("state") not in ("OPEN", "RESOLVED")
                            or not isinstance(record.get("id"), str)):
                        raise ValueError("malformed risk-worker fault record")
                except ValueError:
                    record = {"version": 1, "id": "rwf-unreadable-" + hashlib.sha256(raw).hexdigest()[:16],
                              "state": "OPEN", "cause": "FAULT_RECORD_UNREADABLE", "causes": {}, "events": 0,
                              "exposure_at_fault": {"state": "UNKNOWN", "positions": []}}
        except OSError:
            record = {"version": 1, "id": "rwf-unreadable-io", "state": "OPEN", "cause": "FAULT_RECORD_UNREADABLE",
                      "causes": {}, "events": 0, "exposure_at_fault": {"state": "UNKNOWN", "positions": []}}
        marker = marker_risk if isinstance(marker_risk, dict) and isinstance(marker_risk.get("id"), str) else None
        if marker is not None and marker.get("state") == "OPEN" and (
                record is None or (record.get("id") != marker["id"] and record.get("state") != "OPEN")):
            record = dict(marker, recorded_from="safety_session_marker")
        if record is None:
            return
        if record.get("state") == "OPEN" and record["id"] in acknowledged:
            record = dict(record, state="RESOLVED", resolution="OWNER_ACKNOWLEDGED", resolved_at=now_ist().isoformat())
            try:
                atomic_json(self.risk_fault_path, record)
            except OSError:
                pass                             # re-written below through the lane (version bump)
        elif record.get("state") == "OPEN":
            record = dict(record, carried_over=True, restarts=int(record.get("restarts", 0)) + 1)
            self.runner.journal.write_event("ERROR", "live_safety", "risk-worker fault carried over from an earlier run",
                                            json.dumps({k: record.get(k) for k in ("id", "cause", "first_at", "exposure_at_fault")}))
        self.risk_fault = record
        self.risk_version += 1                   # (re)written durably: marker-only, carried or resolved

    def exposure(self):
        """Paper exposure from all evidence, not only the in-memory position (24 Oct):
        the durable trade ledger (OPEN positions no journal verifies), earlier-day
        journal OPEN positions not re-adopted, and the monitored position itself.
          FLAT            no position anywhere in the evidence;
          OPEN_MONITORED  the open position's stops run on fresh, valid quotes;
          OPEN_UNVERIFIED a position is held but its stops are not verified yet
                          (restored, no or stale quote): cause names why;
          UNRESOLVED      evidence of an OPEN position that is not reconstructed or
                          monitored. Never reported as FLAT; entries stay closed."""
        position = self.runner.engine.position
        held = position is not None and position.is_open
        ledger = getattr(self.runner.alerts, "exit_reconciliation", {}).get("open_unverified") or {}
        unresolved = [f"{day}:{pid}" for day, pids in sorted(ledger.items()) for pid in pids]
        restored = getattr(self, "restored_prior_position", None)
        held_id = position.position_id if held else None
        unresolved += [key for key in self.prior_open_positions
                       if key != restored and not key.endswith(f":{held_id}")]
        base = {"stop_evaluations": self.stop_evaluations,
                "last_stop_evaluation_at": (self.last_stop_evaluation_at.isoformat()
                                            if self.last_stop_evaluation_at else None)}
        if unresolved:
            cause = ("LEDGER_OPEN_POSITION_UNVERIFIED" if ledger else
                     "PRIOR_DAY_JOURNAL_UNREADABLE" if any(k.endswith("UNREADABLE_POSITION_STATE") for k in unresolved)
                     else "PRIOR_DAY_POSITION_NOT_RESTORED")
            return {"state": "UNRESOLVED", "cause": cause, "positions": unresolved, **base}
        if held:
            # rc-.10 (RW5): protected only with a live worker, no risk fault and a
            # completed stop check in the last 2 s.
            worker = getattr(self, "worker", None)
            stale = self.last_check is None or time.monotonic() - self.last_check >= 2
            if worker is not None and not worker.is_alive():
                cause = "RISK_WORKER_DEAD"
            elif self.risk_fault_open():
                cause = self.risk_fault.get("cause") or "RISK_WORKER_FAULT"
            elif self.restored_position_id:
                cause = "RESTORED_POSITION_MONITORING_UNVERIFIED"
            elif self.latched or self.reason != "OK":
                cause = self.latched or self.reason
            elif stale:
                cause = "STOP_EVALUATION_STALE"
            else:
                return {"state": "OPEN_MONITORED", "cause": "", "positions": [held_id], **base}
            return {"state": "OPEN_UNVERIFIED", "cause": cause, "positions": [held_id], **base}
        return {"state": "FLAT", "cause": "", "positions": [], **base}

    def _monitoring_state(self, lag, exposure=None):
        if not self.worker.is_alive():
            return "STOPPED"
        if exposure is not None and exposure["state"] == "UNRESOLVED":
            return "UNRESOLVED"                      # never FLAT while evidence shows a position
        position = self.runner.engine.position
        if lag is None or lag >= 2:
            return "NOT_READY" if self.last_check is None else "DEGRADED"
        if self.reason != "OK" or self.latched:
            return "DEGRADED"
        return "VERIFIED" if position is not None and position.is_open else "FLAT"

    def status(self):
        now = time.monotonic()
        lag = now - self.last_check if self.last_check else None
        alive = self.worker.is_alive()
        if not alive and not self.stop.is_set() and not (
                self.risk_fault_open() and "RISK_WORKER_DIED" in self.risk_fault.get("causes", {})):
            self._risk_fault("RISK_WORKER_DIED")          # RW3 watchdog: a dead worker is recorded
        self._record_risk_fault(.05)                       # retry until durable
        exposure = self.exposure()
        reason = self.latched or self.reason
        if not alive:
            reason = "RISK_WORKER_DEAD"
        if exposure["state"] in ("UNRESOLVED", "OPEN_UNVERIFIED") and reason == "OK":
            reason = exposure["cause"]
        if self.risk_fault_open() and reason == "OK":
            reason = self.risk_fault.get("cause") or "RISK_WORKER_FAULT"
        return {"healthy": alive and not self.latched and self.reason == "OK" and lag is not None and lag < 2
                           and self.runner.journal.healthy and not self.risk_fault_open()
                           and exposure["state"] in ("FLAT", "OPEN_MONITORED"),
                "reason": reason, "checks": self.checked,
                "risk_worker_fault": self._risk_snapshot(),
                "risk_worker_fault_recorded": self.risk_version == self.risk_recorded,
                "monitoring": self._monitoring_state(lag, exposure), "worker_alive": alive,
                "exposure": exposure,
                "lag_seconds": lag,
                "last_attempt_age_seconds": now - self.last_attempt if self.last_attempt else None,
                "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
                "last_stop_evaluation_at": (self.last_stop_evaluation_at.isoformat()
                                            if self.last_stop_evaluation_at else None),
                "stop_evaluations": self.stop_evaluations,
                "restored_position_unverified": self.restored_position_id,
                "entries_paused": self.entries_paused, "startup_blocks": self.startup_blocks,
                "invalid_reconciliation": getattr(self, "invalid_reconciliation", {}),
                "restored_prior_position": getattr(self, "restored_prior_position", None),
                "prior_open_positions": self.prior_open_positions,
                "last_check_seconds": self.last_duration,
                "max_check_interval_seconds": self.max_interval, "prior_session": self.prior_session,
                "persistence": self._persistence(),
                "entry_policy": self.policy,
                "same_day_recovery": ("VERIFIED" if self.same_day_verified else "UNVERIFIED")
                                     if self.same_day_recovery else None,
                "journal_reconciled": self.journal_reconciled,
                "gap_hold_seconds": max(0.0, self.gap_hold_until - now), "recent_gaps": self.gaps[-5:],
                "last_io_block": self.io_block,
                "journal": self.runner.journal.lane.status(), "external": self.io.status(),
                "outbox": self.runner.alerts.status(), "logging": self.logging.status()}

    def _stale_seconds(self):
        return None if self.last_attempt is None else time.monotonic() - self.last_attempt

    def _probe_context(self):
        holder = getattr(self.runner.engine, "_lock_holder", None)
        return {"lock_holder": None if holder is None else
                {"thread": holder[0], "method": holder[1], "held_seconds": round(time.monotonic() - holder[2], 3)},
                "iterations_since_check": self.iterations - self._mark[0],
                "lock_busy_since_check": self.lock_busy - self._mark[1],
                "cycle_phase": getattr(self.runner, "_cycle_phase", None)}

    def close(self):
        self.stop.set()
        self.worker.join(1)
        self.probe.close()
        if self.policy == "recoverable":
            return self._close_recoverable()
        drained = {"risk_worker": not self.worker.is_alive(), "external": self.io.close(1),
                   "reports": self.reports.close(1), "analyzer": self.runner.analyzer.close(),
                   "journal": self.runner.journal.close(30), "outbox": self.runner.alerts.close(),
                   "logging": self.logging.finish()}
        reasons = [f"{name.upper()}_NOT_DRAINED" for name, ok in drained.items() if not ok]
        return self._write_close_marker(reasons)

    def _close_recoverable(self):
        """24 Oct shutdown order (recoverable). Position finality first: the journal
        drains and the marker records the exposure before anything waits on SMTP.
        Then this run's notifications (the daily summary) get NOTIFY_DRAIN_SECONDS
        to finish. Reasons are exact: <X>_NOT_DRAINED means work was left;
        <X>_FAULTED means the lane drained but faulted earlier in the session.
        Neither makes the session CLEAN, and neither alone blocks the next start."""
        journal = self.runner.journal
        journal.close(30)
        lane = getattr(journal, "lane", None)
        state = {"risk_worker": (not self.worker.is_alive(), False),
                 "journal": (lane is None or lane.finished(), bool(lane is not None and lane.fault))}
        self._write_close_marker(self._lane_reasons(state) + ["NOTIFICATIONS_DRAINING"])
        alerts = self.runner.alerts
        if hasattr(alerts, "drain_report"):
            alerts.close(drain=NOTIFY_DRAIN_SECONDS)
            report = alerts.drain_report
            state["outbox"] = (report.get("drained", False), report.get("faulted", False))
        else:
            report = {}
            state["outbox"] = (alerts.close() is not False, False)
        # 3 Nov: a slow send later recorded DELIVERED (OutboxAlerts.recovered_delivery_fault).
        recovered = list(report.get("recovered_faults") or [])
        for name, part in (("external", self.io), ("reports", self.reports),
                           ("analyzer", getattr(self.runner.analyzer, "lane", None))):
            if part is None:
                state[name] = (self.runner.analyzer.close() is not False, False)
                continue
            part.close(1)
            faulted = bool(part.fault)
            # 2 Nov: the external lane only reads market data (option chain, REST
            # candles); entries were already halted by the fault. A fault followed by
            # a successful fetch is recorded as recovered, not a session failure.
            if name == "external" and faulted and part.finished() and part.recovered():
                recovered.append({"lane": name, "fault": part.fault, "fault_events": part.faults})
                faulted = False
            state[name] = (part.finished(), faulted)
        self.logging.finish()
        state["logging"] = (not self.logging.worker.is_alive(), bool(self.logging.fault))
        return self._write_close_marker(self._lane_reasons(state), notifications=report,
                                        recovered=recovered)

    @staticmethod
    def _lane_reasons(state):
        reasons = []
        for name, (drained, faulted) in state.items():
            if not drained:
                reasons.append(f"{name.upper()}_NOT_DRAINED")
            elif faulted:
                reasons.append(f"{name.upper()}_FAULTED")
        return reasons

    def _write_close_marker(self, reasons, notifications=None, recovered=None):
        reasons = list(reasons)
        if self.latched:
            reasons.append(self.latched)
        position = self.runner.engine.position
        open_id = position.position_id if position is not None and position.is_open else None
        if open_id:
            reasons.append("POSITION_STILL_OPEN")
        journal = self.runner.journal
        unresolved = journal.unresolved() if hasattr(journal, "unresolved") else []
        if unresolved:
            reasons.append("POSITION_PERSISTENCE_UNCONFIRMED")
        if getattr(journal, "emergency", ""):
            reasons.append(journal.emergency)
        # Stabilization 2026-10-22: the next morning is blocked only when paper
        # exposure itself is unresolved (open position, unconfirmed transition,
        # persistence emergency, or a journal writer that never finished). A
        # historical lane fault whose queue fully drained is reported, not blocking.
        lane = getattr(journal, "lane", None)
        journal_finished = lane is None or not lane.worker.is_alive()
        exposure = bool(open_id or unresolved or getattr(journal, "emergency", "") or not journal_finished)
        # rc-.9 (OF5): the second durable copy of an OPEN outbox storage-fault episode.
        alerts = self.runner.alerts
        storage_fault = None
        if getattr(alerts, "storage_fault_open", None) is not None and alerts.storage_fault_open():
            storage_fault = alerts.fault_snapshot()
            reasons.append("OUTBOX_STORAGE_FAULT_UNRESOLVED")
        risk_fault = None
        if self.risk_fault_open():
            risk_fault = self._risk_snapshot()
            reasons.append("RISK_WORKER_FAULT_UNRESOLVED")
        if reasons:
            record = {"state": "UNRESOLVED", "started_at": self.started_at, "closed_at": now_ist().isoformat(),
                      "reasons": reasons, "open_position_id": open_id, "exposure_unresolved": exposure,
                      "unresolved_transitions": [{k: t[k] for k in ("seq", "position_id", "status", "persistence")}
                                                 for t in unresolved]}
        else:
            record = {"state": "CLEAN", "closed_at": now_ist().isoformat()}
        if notifications:
            record["notifications"] = notifications
        if recovered:
            record["recovered_faults"] = recovered
        if storage_fault:
            record["outbox_storage_fault"] = storage_fault
        if risk_fault:
            record["risk_worker_fault"] = risk_fault
        try:
            atomic_json(self.marker, record)
        except Exception:
            # The ARMED marker stays: still never CLEAN.
            LOGGER.exception("Could not write the safety marker (%s)", record["state"])
        return not reasons
