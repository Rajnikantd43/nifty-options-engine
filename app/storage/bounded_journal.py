"""Live-only ordered journal adapter; replay and frozen CsvStore stay unchanged.

Recovery 2026-10-21 (Claude, after Codex's interrupted session): every WRITE is
enqueued on the single ordered lane even after the lane has latched a fault, so a
0.1 s deadline miss can no longer silently drop candles, decision inputs, cycle
records or S3 forward rows for the rest of the run. The fault itself stays latched
(entries remain closed). Only a full queue refuses a write, and that is counted
in `lane.dropped`. Pure reads and path lookups are not I/O-lane jobs: a timed-out
read returning False would corrupt callers such as the frozen S3 tracker.

P0 2026-10-22 (PR03, Codex audit): position transitions (`write_paper_trade`) are
critical. They use the lane's reserved capacity and ordered overflow, so a queue
saturated by telemetry sheds telemetry, never an exit. Each transition carries a
sequence number and a PERSISTENCE state, separate from the engine's in-memory
EXECUTION state: QUEUED until the worker's fsync'd write returns True (DURABLE),
FAILED/REJECTED/REFUSED otherwise. A failure is an operational emergency: the
journal reports unhealthy, entries stay closed, and the session cannot be marked
CLEAN. The latest state of every position is retained in memory; `close`
re-appends the latest position_state row for any position whose transitions are
unconfirmed. Recovery takes the newest row per position, so that write is
idempotent. A second CLOSED transition for one position is refused (duplicate exit).

Stabilization 2026-10-22: `recovery` (seconds, None = strict) lets the paper
"recoverable" entry policy read lane health as current rather than sticky: a
0.1 s caller-deadline miss on telemetry no longer reports the data directory
unwritable for the rest of the day once later writes complete. A position
persistence emergency and any unconfirmed position transition stay blocking
under both policies.

Storage fix 2026-10-24 (recoverable only): telemetry writes and the write probe
are background lane jobs. A write that is still running at the 0.1 s caller
deadline is ACCEPTED (it stays queued, in order) instead of latching
DEADLINE_EXCEEDED. Its real outcome still counts: a write that fails latches
IO_FAILED, one that runs past STUCK_SECONDS latches SLOW_IO, and a stuck or
backed-up lane reports LANE_STUCK, so genuinely unhealthy storage still closes
entries. Position transitions are unchanged (reserved, critical, acknowledged
by sequence number). Strict policy is unchanged.
"""
from copy import deepcopy
import logging
import threading
import time
from app.utils.deadline_lane import DeadlineLane

LOGGER = logging.getLogger(__name__)

# CsvStore calls that write (or probe writability). Everything else is a direct call.
STORE_WRITES = ("append", "append_one", "log_event", "writable", "ensure_ready")
JOURNAL_CAPACITY = 4096         # about 13 min of 5 Hz position updates with the disk blocked
CRITICAL_RESERVE = 256          # slots only position transitions may use
RESOLVED = ("DURABLE", "RECONCILED")
STUCK_BACKLOG = 64              # queued jobs (about 13 s of 5 Hz updates) = storage not keeping up
MISSED = object()               # background write still running at its caller deadline


def _lane_write(lane, fn, recovery):
    """One ordered write. Recoverable: a deadline miss is not a failure (see module doc)."""
    if recovery is None:
        return lane.call(fn, .1, default=False, critical=True)
    receipt = []
    result = lane.call(fn, .1, default=False, critical=True, receipt=receipt,
                       background=True, missed=MISSED)
    if result is not MISSED:
        return result
    # Queued and still running: accepted unless the lane is stuck. A probe is
    # answered by the same rule (slow storage is writable; stuck storage is not).
    return not lane.stuck()


class BoundedStore:
    def __init__(self, target, lane, recovery=None):
        self.target, self.lane, self.recovery = target, lane, recovery

    @property
    def recently_healthy(self):
        return not self.lane.current_fault(self.recovery) and self.target.recently_healthy

    def __getattr__(self, name):
        value = getattr(self.target, name)
        if not callable(value) or name not in STORE_WRITES:
            return value
        def invoke(*args, **kwargs):
            args, kwargs = deepcopy((args, kwargs))
            return _lane_write(self.lane, lambda: value(*args, **kwargs), self.recovery)
        return invoke


class BoundedJournal:
    def __init__(self, target, recovery=None):
        self.target, self.recovery = target, recovery
        self.lane = DeadlineLane("ordered-journal", capacity=JOURNAL_CAPACITY, reserve=CRITICAL_RESERVE,
                                 stuck_backlog=STUCK_BACKLOG if recovery is not None else None)
        self.store = BoundedStore(target.store, self.lane, recovery)
        self._transitions_lock = threading.Lock()
        self._settled = threading.Condition(self._transitions_lock)
        self._local = threading.local()     # last transition seq written by this thread
        self._seq = 0
        self.transitions = {}       # seq -> {"seq", "position_id", "status", "persistence", "queued_at"}
        self.latest = {}            # position_id -> (seq, frozen position)
        self.emergency = ""

    @property
    def healthy(self):
        return (self.target.healthy and not self.lane.current_fault(self.recovery)
                and not self.emergency)

    @healthy.setter
    def healthy(self, value):
        if not value:
            self.lane.fault = "JOURNAL_UNHEALTHY"

    def __getattr__(self, name):
        value = getattr(self.target, name)
        if not callable(value):
            return value
        def invoke(*args, **kwargs):
            # Frozen copies preserve transition order even if caller mutates an
            # open position while a disk write is delayed. No coalescing, and no
            # write is skipped because an earlier one was slow.
            args, kwargs = deepcopy((args, kwargs))
            return _lane_write(self.lane, lambda: value(*args, **kwargs), self.recovery)
        return invoke

    # ------------------------------------------------------- critical transitions
    def _raise_emergency(self, code, detail):
        if not self.emergency:
            self.emergency = code
        LOGGER.critical("POSITION PERSISTENCE EMERGENCY %s: %s", code, detail)

    def write_paper_trade(self, position):
        frozen = deepcopy(position)
        status = "OPEN" if frozen.is_open else "CLOSED"
        self._local.seq = None              # a refused transition must not reuse an older seq
        with self._transitions_lock:
            duplicate = status == "CLOSED" and any(
                t["position_id"] == frozen.position_id and t["status"] == "CLOSED"
                for t in self.transitions.values())
            if not duplicate:
                self._seq += 1
                seq = self._seq
                self.transitions[seq] = {"seq": seq, "position_id": frozen.position_id, "status": status,
                                         "persistence": "QUEUED", "queued_at": time.time()}
                self.latest[frozen.position_id] = (seq, frozen)
                self._local.seq = seq
        if duplicate:
            self._raise_emergency("DUPLICATE_EXIT_REFUSED", frozen.position_id)
            return False

        def job():
            ok = False
            try:
                ok = bool(self.target.write_paper_trade(frozen))
                return ok
            finally:
                self._settle(seq, "DURABLE" if ok else "FAILED")
        receipt = []
        result = self.lane.call(job, .1, default=False, critical=True, reserved=True, receipt=receipt)
        if receipt and receipt[0] in ("REJECTED", "REFUSED"):
            self._settle(seq, receipt[0])           # never ran; latest state is kept for close()
        return result

    def _settle(self, seq, persistence):
        with self._settled:
            record = self.transitions[seq]
            record["persistence"] = persistence
            self._settled.notify_all()
        if persistence not in RESOLVED:
            self._raise_emergency(f"POSITION_PERSISTENCE_{persistence}",
                                  f"{record['position_id']} {record['status']} seq={seq}")

    # ------------------------------------------------- transaction commit (2026-10-22)
    def last_seq(self):
        """Sequence of the last position transition written by the calling thread."""
        return getattr(self._local, "seq", None)

    def is_resolved(self, seq):
        """True once that transition is durable (fsync confirmed) or reconciled."""
        with self._transitions_lock:
            record = self.transitions.get(seq)
            return bool(record) and record["persistence"] in RESOLVED

    def wait_resolved(self, seq, timeout):
        """Block (never under the position lock) until durable, failed or timeout.
        Returns the persistence state: DURABLE/RECONCILED, FAILED/REJECTED/REFUSED,
        or QUEUED when the deadline passed with the write still in flight."""
        deadline = time.monotonic() + timeout
        with self._settled:
            while True:
                record = self.transitions.get(seq)
                if record is None:
                    return "UNKNOWN"
                if record["persistence"] != "QUEUED":
                    return record["persistence"]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "QUEUED"
                self._settled.wait(remaining)

    def unresolved(self, older_than=0.0):
        """Position transitions whose durable write is not confirmed (in flight included)."""
        cutoff = time.time() - older_than
        with self._transitions_lock:
            return [dict(t) for t in self.transitions.values()
                    if t["persistence"] not in RESOLVED and t["queued_at"] <= cutoff]

    def persistence_status(self):
        with self._transitions_lock:
            states = [t["persistence"] for t in self.transitions.values()]
        return {"emergency": self.emergency, "transitions": len(states),
                "durable": sum(s in RESOLVED for s in states),
                "unresolved": [{k: t[k] for k in ("seq", "position_id", "status", "persistence")}
                               for t in self.unresolved()]}

    def _reconcile(self):
        """Re-append the latest full state of each position with an unconfirmed
        transition. Recovery reads the newest position_state row per position, so
        this is idempotent; paper_trades.csv is not rewritten (no duplicate rows)."""
        from app.storage.position_codec import encode
        for position_id in {t["position_id"] for t in self.unresolved()}:
            seq, position = self.latest[position_id]
            try:
                ok = self.target.store.append_one("position_state.csv", (position_id, encode(position)))
            except Exception:
                LOGGER.exception("Reconciliation write failed for %s", position_id)
                ok = False
            if ok:
                with self._settled:
                    for t in self.transitions.values():
                        if t["position_id"] == position_id and t["seq"] <= seq and t["persistence"] not in RESOLVED:
                            t["persistence"] = "RECONCILED"
                    self._settled.notify_all()
                LOGGER.warning("Reconciled position %s at seq %s after an unconfirmed write", position_id, seq)

    def close(self, timeout=30):
        drained = self.lane.close(timeout)
        if self.unresolved() and not self.lane.worker.is_alive():
            # The disk owner has exited; one bounded attempt from a fresh thread.
            fixer = threading.Thread(target=self._reconcile, name="journal-reconcile", daemon=True)
            fixer.start()
            fixer.join(5)
        return drained and not self.unresolved()
