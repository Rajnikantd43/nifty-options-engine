"""Live-only durable bounded alert intent; queue acceptance is not delivery.

SMTP has no exactly-once transaction. A SENDING record found after restart is
UNKNOWN, not automatically resent; pending unsent messages are replayed.

Stabilization 2026-10-22:
- PR01 (both policies): an entry's intent key is bound before it is persisted,
  and a refused entry is withdrawn by one ordered storage job plus an in-memory
  guard checked by the sender, so a persist that completes after the caller's
  deadline can no longer deliver a refused setup email. If the email had already
  started sending, the same job queues the correction notice.
- Paper "recoverable" policy only (owner approval required): an entry intent is
  persisted as HELD (never deliverable) within ENTRY_PERSIST_DEADLINE. The engine
  opens the paper position and then RELEASES it for delivery, or WITHDRAWS it if
  the post-persist freshness check refuses. No setup email can describe a trade
  that was not opened, and entry authorization no longer waits for SMTP. A
  released entry notice is never expired (it describes an open position); one sent
  late is labelled DELAYED. Delivery health is current, not sticky: entries need a
  healthy remote channel and no released entry notice undelivered for longer than
  ENTRY_BACKLOG_SECONDS.

24 Oct (rc-.9, both policies): a failed outbox storage write opens a durable
storage-fault EPISODE (alert_outbox/storage_fault.state, also copied into the
safety close marker). While it is OPEN the outbox is unhealthy, whatever the lane
recovery timers say; lane recovery alone never clears it. It is RESOLVED only when
no failed write is still unstored (ordinary notices are retained and retried, exit
obligations as before), nothing was lost (or the owner acknowledged that exact
episode id), the lanes have recovered, and a write/read-back probe has passed after
the latest failure. An episode carried over from an earlier run with lost or
unstored notices is resolved only by the owner. Invariants OF1-OF10:
docs/OUTBOX_HEALTH_2026-10-24.md.
"""
import hashlib
import json
from pathlib import Path
import threading
import time
import uuid
from copy import deepcopy
from datetime import date, datetime, timedelta
from app.alerts.manager import AlertManager
from app.alerts.base import DeliveryResult
from app.utils.deadline_lane import EVENTS, DeadlineLane
from app.utils.durable_artifacts import atomic_json


FINISHED = ("DELIVERED", "EXPIRED", "WITHDRAWN", "ACKNOWLEDGED")   # terminal states that need no action
STICKY = ("AMBIGUOUS_DELIVERY_AFTER_RESTART", "UNRESOLVED_DELIVERY_AFTER_RESTART",
          "EXIT_RECONCILIATION_UNREADABLE",
          "UNRESOLVED_ENTRY_INTENT_AFTER_RESTART")
ENTRY_PERSIST_DEADLINE = 1.0     # durable intent write, recoverable policy
EXIT_RESERVE = 4                 # storage-lane slots only exit-notice obligations may use (recoverable)


def obligation_id(commit):
    """Deterministic id of the exit notice owed for one durable position transition."""
    text = json.dumps({k: commit.get(k) for k in ("position_id", "is_open", "remaining_quantity")}, sort_keys=True)
    return "exit-" + hashlib.sha256(text.encode()).hexdigest()[:24]
SEND_PROTOCOL = 2                # 24 Oct: claim, durable pre-send stamp, then SMTP (recoverable)
ENTRY_BACKLOG_SECONDS = 120.0    # released entry notice still undelivered -> entries closed
RETRY_DELAYS = (30.0, 120.0, 300.0)  # recoverable: resend a KNOWN failed send (never SENDING)
FAULT_STATE = "storage_fault.state"  # durable storage-fault episode (not *.json: never a record)
PROBE_FILE = "storage_probe.state"
RETAIN_LIMIT = 256               # ordinary notices kept for retry after a failed write; beyond: lost
LOCKED_SWEEPS = 20               # a record unreadable (locked) for this many sweeps is a fault


def _read(path, attempts=5):
    """Windows: a reader can hit PermissionError while another worker's atomic
    os.replace swaps the file (see atomic_json). Retry briefly, then raise."""
    for attempt in range(attempts):
        try:
            return json.loads(Path(path).read_text())
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(.02)


def _position_facts(position):
    """What a recreated exit notice says, kept in the obligation index (survives the
    journal leaving the scan window)."""
    closed = getattr(position, "closed_at", None)
    return {"direction": str(getattr(getattr(position, "direction", None), "value", "")),
            "exit_reason": str(getattr(getattr(position, "exit_reason", None), "value", "") or ""),
            "symbol": str(getattr(getattr(position, "contract", None), "trading_symbol", "")),
            "exit_premium": getattr(position, "exit_premium", None),
            "closed_at": closed.isoformat() if closed else None,
            "realised_pnl": getattr(position, "realised_pnl", None)}


class OutboxAlerts(AlertManager):
    def __init__(self, original, root, capacity=128, policy="strict", recovery=None,
                 committed=None, acknowledged=(), exits=None, acknowledged_days=(),
                 acknowledged_exits=(), today=None, reconciled_positions=(),
                 acknowledged_faults=(), marker_fault=None):
        super().__init__(original.settings, original.notifiers, original.state)
        self.root = Path(root)
        self.capacity = capacity
        self.policy, self.recovery = policy, recovery
        # Storage-fault episode (rc-.9). Set before the lanes so their hook can open it.
        self.fault_lock = threading.Lock()
        self.storage_fault = None       # the current or latest episode (dict), or None
        self.fault_event_seq = 0        # EVENTS order of the latest failure event
        self.fault_event_at = None      # monotonic time of the latest failure event
        self.fault_version = 0          # episode changes (fault_dirty: not yet confirmed durable)
        self.recorded_version = 0       # latest version whose own write completed
        self.acknowledged_faults = set(acknowledged_faults)
        self.unpersisted = {}           # ordinary notices whose write failed: id -> document
        self.finals = {}                # delivery outcomes whose record write failed: id -> (path, doc)
        self.locked = {}                # record path -> consecutive sweeps it could not be read
        self.lost_ids = set()           # notices recorded as lost (never retained or resent)
        self.fault_lane = DeadlineLane("outbox-fault-record", 2)
        # 24 Oct (exit obligations): under the recoverable policy a few storage slots
        # and the ordered overflow are reserved for exit notices, so a full queue can
        # delay an exit notice but never drop it.
        self.io = DeadlineLane("outbox-storage", 16, reserve=EXIT_RESERVE if policy == "recoverable" else 0,
                               on_failure=self._storage_failure)
        self.delivery = DeadlineLane("outbox-delivery", 1, on_failure=self._storage_failure)
        self.stopping = threading.Event()
        self._fault = ""
        self.fault_at = None
        self.fault_seq = 0
        self.fault_codes = set()        # every code latched this run (`fault` keeps only the latest)
        self.late_sends = set()         # ids whose SMTP outlived the delivery deadline
        self.send_outcomes = {}         # id -> DELIVERED/FAILED, as the delivery worker recorded it
        self.last_delivered_at = None
        self.delivered_seq = 0
        self.receipts = {}
        self.receipt_lock = threading.Lock()
        self.withdrawn = set()          # entry keys that must never be delivered
        self.released = {}              # entry key -> release time, until delivered
        # Transaction protocol (recoverable): a HELD notice is released only when its
        # position transition is durable. key -> predicate (in memory, this run).
        self.holds = {}
        # committed(commit) -> True/False/None reads the durable position journal;
        # used at start to resolve HELD notices left by a killed process.
        self.committed = committed
        self.acknowledged = set(acknowledged)   # owner-acknowledged ambiguous SENDING ids
        self.restart_resolutions = []
        # Exit obligations not yet durable in this process: id -> document. Each is
        # retried until its record exists; while any remain the outbox is unhealthy.
        self.obligations = {}
        # exits() -> [(commit, PaperPosition)] for today's durable closing transitions
        # (position journal); used at start to recreate a notice that never persisted.
        self.exits = exits
        self.acknowledged_days = set(acknowledged_days)
        self.acknowledged_exits = set(acknowledged_exits)
        self.today = today
        self.reconciled_positions = set(reconciled_positions)
        self.exit_reconciliation = {}   # last start's classification (status)
        # Shutdown drain (24 Oct): ids this run created, and how many of them the
        # latest completed sweep found unfinished (HELD, PENDING or SENDING).
        self.mine = set()
        # SR1 (24 Oct): send claims acknowledged by the storage worker, in order,
        # whose SMTP has not been submitted yet (owned receipts; this process only).
        self.claimed = {}
        self.open_records = 0
        self.scans = 0
        self.drain_report = {}
        self._load_fault_state(marker_fault)
        self.carried_over = self._archive_previous_days()
        self._inventory_restart_leftovers()
        self._reconcile_exit_notices()
        self.worker = threading.Thread(target=self._run, name="alert-outbox", daemon=True)
        self.worker.start()

    @property
    def fault(self):
        return self._fault

    @fault.setter
    def fault(self, code):
        if code:
            self.fault_at = time.monotonic()
            self.fault_seq = next(EVENTS)
            self.fault_codes.add(code)
        self._fault = code

    @property
    def durable_intent(self):
        return self.policy == "recoverable"

    @property
    def defer_close(self):
        """Recoverable: LiveSafety.close() closes (and drains) the outbox."""
        return self.durable_intent

    def _archive_previous_days(self):
        """Recovery 2026-10-21: keep the live folder to today's intents. Finished
        records from earlier days move to archive/<day>/; unfinished ones (PENDING,
        SENDING, FAILED) move to unresolved/<day>/ and are journalled, never resent.
        Same-day records are left in place, so a same-day restart still reports
        AMBIGUOUS/UNRESOLVED delivery as before."""
        from datetime import date, datetime
        if not self.root.exists():
            return 0
        carried = 0
        for path in list(self.root.glob("*.json")):
            try:
                doc = json.loads(path.read_text())
                # A notice requeued from an earlier day carries the day it was requeued.
                day = (date.fromisoformat(doc["carry_day"]) if doc.get("carry_day")
                       else datetime.fromtimestamp(float(doc["created_at"])).date())
            except (OSError, ValueError, KeyError, TypeError):
                continue                               # unreadable: left for review in place
            if day >= date.today():
                continue
            finished = doc.get("state") in FINISHED
            target = self.root / ("archive" if finished else "unresolved") / day.isoformat()
            target.mkdir(parents=True, exist_ok=True)
            path.replace(target / path.name)
            if not finished:
                carried += 1
                with open(self.root / "unresolved.jsonl", "a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"id": doc.get("id"), "state": doc.get("state"),
                                             "subject": doc.get("subject"), "day": day.isoformat(),
                                             "archived_at": time.time()}) + "\n")
        return carried

    def _inventory_restart_leftovers(self):
        """Classify same-day records left by an earlier run, before this run can
        dispatch anything. (Previously done on the sender's first scan, about 0.1 s
        after start, so a record this run wrote first could be misread as a
        restart leftover and latch a sticky fault.)

        Recoverable policy (transaction protocol): a HELD notice carries the
        position transition it describes. If that transition is in the durable
        position journal, the notice is released (it will be labelled DELAYED);
        if it is not, the transaction never committed and the notice is
        WITHDRAWN. Unknown evidence keeps a sticky fault. A KNOWN failed send is
        retried. An ambiguous SENDING record stays a sticky fault unless the owner
        acknowledged its id in data/position_reconciliation.json."""
        if not self.root.exists():
            return
        for path in self.root.glob("*.json"):
            try:
                doc = _read(path)
                state = doc.get("state")
            except (OSError, ValueError, AttributeError):
                continue
            if state == "SENDING":
                if (self.durable_intent and doc.get("send_protocol") == SEND_PROTOCOL
                        and "smtp_started_at" not in doc):
                    # 24 Oct (SR1): claimed, but the durable pre-send stamp was never
                    # written, so SMTP was never invoked. Safe to send exactly once.
                    doc.update(state="PENDING", recovered_after_restart=True)
                    atomic_json(path, doc)
                    self.restart_resolutions.append((doc.get("id"), "SENDING", "NOT_STARTED_REQUEUED"))
                elif doc.get("id") in self.acknowledged:
                    doc.update(state="ACKNOWLEDGED", acknowledged_at=time.time())
                    atomic_json(path, doc)
                    self.restart_resolutions.append((doc.get("id"), "SENDING", "ACKNOWLEDGED"))
                else:
                    self.fault = "AMBIGUOUS_DELIVERY_AFTER_RESTART"
            elif state == "FAILED" and self.durable_intent:
                self.restart_resolutions.append((doc.get("id"), "FAILED", "RETRY"))
            elif state in ("FAILED", "EXPIRED"):
                self.fault = "UNRESOLVED_DELIVERY_AFTER_RESTART"
            elif state == "HELD":
                verdict = None
                if self.durable_intent and self.committed is not None and doc.get("commit"):
                    try:
                        verdict = self.committed(doc["commit"])
                    except Exception:
                        verdict = None
                if verdict is True:
                    doc.update(state="PENDING", released_at=time.time(), recovered_after_restart=True)
                    atomic_json(path, doc)
                    if doc.get("kind") == "ENTRY":
                        self.released[doc["id"]] = time.monotonic()
                    self.restart_resolutions.append((doc["id"], "HELD", "RELEASED_COMMITTED"))
                elif verdict is False:
                    doc.update(state="WITHDRAWN", withdrawn_reason="NOT_COMMITTED_BEFORE_RESTART")
                    atomic_json(path, doc)
                    self.restart_resolutions.append((doc["id"], "HELD", "WITHDRAWN_NOT_COMMITTED"))
                else:
                    self.fault = "UNRESOLVED_ENTRY_INTENT_AFTER_RESTART"

    # ------------------------------------------------------- storage-fault episode
    def _storage_failure(self, cause, detail=""):
        """OF1: one failed write opens (or extends) the episode, at once."""
        with self.fault_lock:
            now = time.time()
            episode = self.storage_fault
            if episode is None or episode["state"] != "OPEN":
                episode = {"version": 1, "id": "osf-" + uuid.uuid4().hex[:16], "state": "OPEN",
                           "opened_at": now, "first_cause": cause, "causes": {}, "events": 0,
                           "lost": [], "unpersisted": [], "carried_over": False,
                           "previous": episode.get("id") if episode else None}
                self.storage_fault = episode
                self.fault_dirty = True
            if cause not in episode["causes"]:
                self.fault_dirty = True
            episode["causes"][cause] = episode["causes"].get(cause, 0) + 1
            episode["events"] += 1
            episode["last_cause"], episode["last_event_at"] = cause, now
            if detail:
                episode["last_detail"] = str(detail)[:200]
            self.fault_event_seq = next(EVENTS)
            self.fault_event_at = time.monotonic()

    def storage_fault_open(self):
        episode = self.storage_fault
        return bool(episode and episode["state"] == "OPEN")

    def _load_fault_state(self, marker_fault):
        """OF5/OF7: an OPEN episode from an earlier run (state file, or the close
        marker when the file is missing or older) is carried over. Notices it held
        unstored died with that process: they are now lost. An unreadable state file
        fails closed with a stable id (derived from its bytes) the owner can name."""
        path = self.root / FAULT_STATE
        document = None
        try:
            if path.exists():
                raw = path.read_bytes()
                try:
                    document = json.loads(raw.decode("utf-8"))
                    if (not isinstance(document, dict) or document.get("state") not in ("OPEN", "RESOLVED")
                            or not isinstance(document.get("id"), str)):
                        raise ValueError("malformed storage fault state")
                except ValueError:
                    self._carry({"version": 1, "id": "osf-unreadable-" + hashlib.sha256(raw).hexdigest()[:16],
                                 "state": "OPEN", "opened_at": time.time(), "first_cause": "FAULT_STATE_UNREADABLE",
                                 "causes": {"FAULT_STATE_UNREADABLE": 1}, "events": 1,
                                 "lost": [{"id": None, "subject": "unknown: storage fault state unreadable"}],
                                 "unpersisted": [], "carried_over": True})
                    return
        except OSError:
            self._carry({"version": 1, "id": "osf-unreadable-io", "state": "OPEN", "opened_at": time.time(),
                         "first_cause": "FAULT_STATE_UNREADABLE", "causes": {"FAULT_STATE_UNREADABLE": 1},
                         "events": 1, "lost": [{"id": None, "subject": "unknown: storage fault state unreadable"}],
                         "unpersisted": [], "carried_over": True})
            return
        marker = marker_fault if isinstance(marker_fault, dict) and isinstance(marker_fault.get("id"), str) else None
        if marker is not None and marker.get("state") == "OPEN" and (
                document is None or (document.get("id") != marker["id"] and document.get("state") != "OPEN")):
            document = dict(marker, recorded_from="safety_session_marker")
        if document is None:
            return
        if document["state"] != "OPEN":
            self.storage_fault = document              # RESOLVED: reported, not blocking
            return
        self._carry(dict(document, carried_over=True))

    def _carry(self, episode):
        episode = dict(episode)
        episode.setdefault("causes", {})
        episode.setdefault("lost", [])
        lost = [item for item in episode.get("unpersisted") or []]
        episode["lost"] = list(episode["lost"]) + [item if isinstance(item, dict) else {"id": item, "subject": None}
                                                    for item in lost]
        episode["unpersisted"] = []
        episode["restarts"] = int(episode.get("restarts", 0)) + 1
        episode["carried_at"] = time.time()
        self.storage_fault = episode
        self.fault_dirty = True
        self.fault_event_seq = next(EVENTS)      # a probe at this start is required
        self.fault_event_at = time.monotonic()

    def _pending_writes(self):
        """Failed writes still unstored, as recorded in the episode (ids, subjects)."""
        items = [{"id": key, "subject": doc.get("subject")} for key, doc in list(self.unpersisted.items())]
        items += [{"id": key, "subject": doc.get("subject"), "outcome": doc.get("state")}
                  for key, (_, doc) in list(self.finals.items())]
        return sorted(items, key=lambda item: item["id"])

    def _track_episode_pending(self):
        episode = self.storage_fault
        if not episode or episode["state"] != "OPEN":
            return None
        pending = self._pending_writes()
        with self.fault_lock:
            if pending != episode.get("unpersisted"):
                episode["unpersisted"] = pending
                self.fault_dirty = True
        return pending

    def _track_episode(self):
        """Keep the episode's unstored list current; resolve it when OF6/OF7 hold."""
        episode = self.storage_fault
        pending = self._track_episode_pending()
        if pending is None:
            return
        lost = bool(episode.get("lost")) and episode["id"] not in self.acknowledged_faults
        if pending or self.obligations or lost:
            return
        recovery = self.recovery if self.durable_intent else None
        if self.io.current_fault(recovery) or self.delivery.current_fault(recovery):
            return
        if recovery is not None and time.monotonic() - (self.fault_event_at or 0) < recovery:
            return
        if not self.io.idle():
            return
        seq = self.fault_event_seq

        def probe():
            token = uuid.uuid4().hex
            path = self.root / PROBE_FILE
            atomic_json(path, {"token": token, "episode": episode["id"]})      # fsync + replace
            same = json.loads(path.read_text(encoding="utf-8")).get("token") == token
            path.unlink()
            return same
        if self.io.call_if_idle(probe, .5, None, background=True) is not True:
            return                                           # failed (a new event) or still running
        with self.fault_lock:
            if (self.fault_event_seq != seq or self.storage_fault is not episode
                    or self.unpersisted or self.finals or self.obligations):
                return                                       # a failure during the probe
            episode.update(state="RESOLVED", resolved_at=time.time(), probe_at=time.time(),
                           resolution="OWNER_ACKNOWLEDGED" if episode.get("lost") else "PROBE_VERIFIED")
            self.fault_dirty = True

    def _record_fault_state(self, wait=.5):
        """OF5: write the episode through its own lane; retried until it lands."""
        if not self.fault_dirty or not self.fault_lane.idle():
            return
        with self.fault_lock:
            snapshot = deepcopy(self.storage_fault)
            version = self.fault_version

        def write():
            atomic_json(self.root / FAULT_STATE, snapshot)
            # Owned receipt: only the write itself marks this exact version durable,
            # so an in-flight, late or failed write never reads as recorded.
            with self.fault_lock:
                self.recorded_version = max(self.recorded_version, version)
            return True
        self.fault_lane.call(write, wait, None, critical=True, background=True, missed="MISSED")

    @property
    def fault_dirty(self):
        """The episode has changes not yet confirmed durable by their own write."""
        return self.fault_version != self.recorded_version

    @fault_dirty.setter
    def fault_dirty(self, changed):
        if changed:
            self.fault_version += 1

    def fault_unrecorded(self):
        return self.fault_dirty

    def fault_snapshot(self):
        with self.fault_lock:
            return deepcopy(self.storage_fault)

    # ------------------------------------------------------------------ health
    def current_fault(self):
        """Strict: any fault, sticky. Recoverable: restart ambiguity stays sticky;
        other faults clear once a delivery has succeeded after them, the lanes have
        recovered and `recovery` seconds have passed."""
        recovery = self.recovery if self.durable_intent else None
        lanes = self.io.current_fault(recovery) or self.delivery.current_fault(recovery)
        own = self._fault
        if own and recovery is not None and own not in STICKY:
            recovered = (self.delivered_seq > self.fault_seq
                         and time.monotonic() - self.fault_at >= recovery)
            own = "" if recovered else own
        # OF2: an OPEN storage-fault episode is never masked by lane recovery; it is
        # named first (its causes are in status()["storage_fault"]).
        return "OUTBOX_STORAGE_FAULT" if self.storage_fault_open() else (own or lanes)

    def entry_backlog(self):
        cutoff = time.monotonic() - ENTRY_BACKLOG_SECONDS
        return [key for key, released in list(self.released.items()) if released < cutoff]

    def healthy(self):
        # OF2/OF5: unhealthy while an episode is OPEN or its latest state is not durable.
        episode_clear = not self.storage_fault_open() and not self.fault_unrecorded()
        if not self.durable_intent:
            return (not (self._fault or self.io.fault or self.delivery.fault) and episode_clear
                    and super().healthy())
        return (not self.current_fault() and not self.entry_backlog() and not self.obligations
                and episode_clear and super().healthy())

    def status(self):
        return {"healthy": self.healthy(), "fault": self._fault, "current_fault": self.current_fault(),
                "storage_fault": self.fault_snapshot(), "storage_fault_recorded": not self.fault_unrecorded(),
                "unstored_notices": len(self.unpersisted) + len(self.finals),
                "policy": self.policy, "carried_over_unresolved": self.carried_over,
                "entry_notices_undelivered": len(self.released), "entry_backlog": len(self.entry_backlog()),
                "held_awaiting_commit": len(self.holds), "restart_resolutions": self.restart_resolutions[-10:],
                "unpersisted_exit_notices": sorted(self.obligations),
                "exit_reconciliation": self.exit_reconciliation,
                "storage": self.io.status(), "delivery": self.delivery.status()}

    # ------------------------------------------------------------- entry path
    def send_entry(self, *args, **kwargs):
        """GATE-1 (2026-10-21): with require_remote the setup email must be SENT to obtain
        a receipt, so a refused entry can leave a setup email behind. If the gate refuses,
        the queued intent is WITHDRAWN when it has not started sending; otherwise a
        correction notice is queued so the email is never read as a paper trade.
        Entry authorization itself is unchanged."""
        self._dispatch_local.entry, self._dispatch_local.entry_key = True, None
        self._dispatch_local.entry_label = getattr(kwargs.get("contract"), "trading_symbol", "") or ""
        try:
            sent, reason = super().send_entry(*args, **kwargs)
        finally:
            self._dispatch_local.entry = False
        key = getattr(self._dispatch_local, "entry_key", None)
        if not sent and key:
            self._withdraw_or_correct(key)
        if self.durable_intent and key:
            reason = ("durable entry intent held until the paper position is recorded" if sent
                      else "entry intent not durably recorded in time, or alert delivery unhealthy")
        return sent, reason

    def prepare_entry(self, commit):
        """Recoverable: the position transition the next entry notice will describe
        ({"position_id", "is_open", "remaining_quantity"}), stored in the HELD record
        so a restart can tell whether it committed."""
        self._dispatch_local.commit = dict(commit)

    def expect_commit(self, commit, when):
        """Recoverable: hold the next notice (an exit) until `when()` is true, i.e.
        its position transition is durable."""
        self._dispatch_local.commit = dict(commit)
        self._dispatch_local.when = when

    def release_entry(self, when=None):
        """Recoverable: the paper position is recorded; deliver its notice once
        `when()` confirms the transition is durable (immediately if None)."""
        key = getattr(self._dispatch_local, "entry_key", None)
        if not self.durable_intent or not key:
            return False
        self._dispatch_local.entry_key = None
        self.holds[key] = when or (lambda: True)
        return True

    def withdraw_entry(self):
        """Recoverable policy: the post-persist check refused; the notice is never sent."""
        key = getattr(self._dispatch_local, "entry_key", None)
        if not key:
            return False
        self._dispatch_local.entry_key = None
        self._withdraw_or_correct(key)
        return True

    def _transition(self, path, expected, changes):
        """Compare-and-set on one record; runs only on the single storage worker.
        True: written. None: compare mismatch (record in another state, or gone);
        not a storage failure (rc-.9). False: unreadable record, a real failure."""
        try:
            doc = _read(path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return False
        if not isinstance(doc, dict) or doc.get("state") not in expected:
            return None if isinstance(doc, dict) else False
        doc.update(changes)
        atomic_json(path, doc)
        return True

    def _persist_obligation(self, key, document):
        """Write one exit-notice obligation. Reserved lane slot (ordered overflow,
        never dropped), no record cap, at most 0.1 s of the caller's time (the exit
        itself is already durable and never waits on this). The write owns its
        receipt: the obligation is cleared only when its record exists."""
        def persist():
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                path = self.root / f"{key}.json"
                if not path.exists():          # single storage worker: create once
                    atomic_json(path, document)
            except OSError:
                self.fault = "EXIT_NOTICE_UNPERSISTED"
                raise
            self.obligations.pop(key, None)
            return True
        receipt = []
        result = self.io.call(persist, .1, False, critical=True, reserved=True, receipt=receipt,
                              background=True)
        if receipt and receipt[0] in ("REJECTED", "REFUSED"):
            self.fault = "EXIT_NOTICE_UNPERSISTED"   # kept in self.obligations; retried
            if receipt[0] == "REJECTED":
                self._storage_failure("EXIT_NOTICE_REJECTED", key)
        return result

    def _retry_obligations(self, rows):
        """Re-persist exit obligations whose write failed or was refused."""
        on_disk = {doc.get("id") for _, doc in rows}
        for key, document in list(self.obligations.items()):
            if key in on_disk:
                self.obligations.pop(key, None)
            elif self.io.idle():
                self._persist_obligation(key, document)

    def _reconcile_exit_notices(self):
        """Restart (recoverable): reconcile every owed exit notice against the durable
        obligation index (alert_outbox/exit_obligations.index) and the notice records,
        wherever they live (live folder, archive/<day>, unresolved/<day>).

        Scanned: the journals of the last EXIT_LOOKBACK_DAYS days and of every day
        after the index's `checked_through`, plus every obligation the index still
        holds open, of any age (nothing is resolved because it is old). States:
          SENT          DELIVERED or ACKNOWLEDGED record;
          UNSENT        known never sent: an earlier-day record moves back with its id,
                        or a missing record is recreated with the deterministic id;
          UNCERTAIN     SENDING that may have reached SMTP: reported, never resent;
          RECONCILED    the owner resolved it ("exit_notices_acknowledged");
          PRE_PROTOCOL  the position was opened before the entry/exit notice protocol
                        (no protocol notice record for it): reported, never emailed.
        A day whose journal does not account for its trade ledger is UNRESOLVED: a
        sticky fault closes entries until the owner acknowledges the day."""
        if not self.durable_intent or self.exits is None:
            return
        index_path = self.root / "exit_obligations.index"
        try:
            index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
        except (OSError, ValueError):
            self.fault = "EXIT_RECONCILIATION_UNREADABLE"
            self.exit_reconciliation = {"unresolved_days": {}, "index": "UNREADABLE"}
            return
        obligations = index.get("obligations", {})
        try:
            # Days still UNRESOLVED are re-scanned at every start, whatever their age:
            # the cursor never makes an open problem undiscoverable.
            found = self.exits(since=index.get("checked_through"),
                               extra=sorted(index.get("unresolved_days", {})))
        except Exception:
            found = None
        if not isinstance(found, dict):
            self.fault = "EXIT_RECONCILIATION_UNREADABLE"
            self.exit_reconciliation = {"unresolved_days": {"UNKNOWN": "SCAN_FAILED"}}
            return
        previous = index.get("unresolved_days", {})
        open_unverified = {d: [p for p in pids if p not in self.reconciled_positions]
                           for d, pids in found.get("open_unverified", {}).items()}
        open_unverified = {d: pids for d, pids in open_unverified.items() if pids}
        days_state, unresolved = {}, {}
        for d in sorted(set(found.get("reasons", {})) | set(open_unverified)):
            reason = found.get("reasons", {}).get(d, "LEDGER_OPEN_POSITION_UNVERIFIED")
            # A day acknowledgement silences only a reviewed problem with no open
            # exposure; it never covers an OPEN ledger position.
            acknowledged = d in self.acknowledged_days and d not in open_unverified
            days_state[d] = {"reason": reason, "open_positions": open_unverified.get(d, []),
                             "acknowledged": acknowledged,
                             "first_seen": previous.get(d, {}).get("first_seen", time.time()),
                             "last_checked": time.time()}
            if not acknowledged:
                unresolved[d] = reason
        resolved_days = sorted(d for d in previous if d not in days_state and d in found["window"])
        if unresolved:
            self.fault = "EXIT_RECONCILIATION_UNREADABLE"
        records, protocol_positions = {}, set()
        folders = [self.root] + sorted(p for p in self.root.glob("archive/*") if p.is_dir()) \
            + sorted(p for p in self.root.glob("unresolved/*") if p.is_dir())
        for folder in folders:
            for path in folder.glob("*.json"):
                try:
                    doc = _read(path)
                except (OSError, ValueError):
                    continue
                commit = doc.get("commit")
                if not commit:
                    continue
                protocol_positions.add(commit.get("position_id"))
                if doc.get("kind") == "EXIT":
                    records[obligation_id(commit)] = (path, doc)
        for day, commit, position in found["exits"]:
            key = obligation_id(commit)
            entry = obligations.setdefault(key, {"day": day, "commit": commit, "state": "UNSENT"})
            entry["position"] = _position_facts(position)
        summary = {"window": [found["window"][0], found["window"][-1]] if found["window"] else [],
                   "sent": 0, "uncertain": [], "requeued": [], "recreated": [], "reconciled": [],
                   "pre_protocol": [], "outstanding": [], "unresolved_days": unresolved,
                   "unreadable": sorted(unresolved), "open_unverified": open_unverified,
                   "acknowledged_days": sorted(d for d, v in days_state.items() if v["acknowledged"]),
                   "resolved_days": resolved_days}
        for key, entry in obligations.items():
            if entry["state"] in ("SENT", "RECONCILED", "PRE_PROTOCOL"):
                summary["sent" if entry["state"] == "SENT" else entry["state"].lower()] = (
                    summary["sent"] + 1 if entry["state"] == "SENT"
                    else summary[entry["state"].lower()] + [key])
                continue
            if key in self.acknowledged_exits:
                entry["state"] = "RECONCILED"
                summary["reconciled"].append(key)
                continue
            if key not in records and entry["commit"].get("position_id") not in protocol_positions:
                entry["state"] = "PRE_PROTOCOL"
                summary["pre_protocol"].append(key)
                continue
            if key not in records:
                self._recreate_exit_notice(key, entry["commit"], entry.get("position", {}))
                entry["state"] = "UNSENT"
                summary["recreated"].append(key)
                summary["outstanding"].append(key)
                continue
            path, doc = records[key]
            state = doc.get("state")
            if state in FINISHED:
                entry["state"] = "SENT"
                summary["sent"] += 1
                continue
            unstarted = (state == "SENDING" and doc.get("send_protocol") == SEND_PROTOCOL
                         and "smtp_started_at" not in doc)
            if state == "SENDING" and not unstarted:
                entry["state"] = "UNCERTAIN"
                summary["uncertain"].append(key)
                if path.parent != self.root:
                    self.restart_resolutions.append((doc.get("id"), "SENDING", "UNCERTAIN_NOT_RESENT"))
                continue
            entry["state"] = "UNSENT"
            summary["outstanding"].append(key)
            if path.parent == self.root:
                continue                      # today's record: the normal restart path owns it
            doc.update(state="PENDING", recovered_after_restart=True, carry_day=date.today().isoformat(),
                       requeued_at=time.time(), requeued_from=path.parent.relative_to(self.root).as_posix())
            doc.setdefault("released_at", time.time())     # its transition is in the journal
            atomic_json(self.root / path.name, doc)
            path.unlink()
            with open(self.root / "unresolved.jsonl", "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"id": doc.get("id"), "requeued_at": doc["requeued_at"],
                                         "from": doc["requeued_from"], "day": entry["day"],
                                         "reason": f"{state} exit notice never sent"}) + "\n")
            self.restart_resolutions.append((doc.get("id"), state, "EXIT_NOTICE_REQUEUED"))
            summary["requeued"].append(key)
        today = self.today() if self.today else date.today()
        index = {"version": 1, "checked_through": (today - timedelta(days=1)).isoformat(),
                 "updated_at": time.time(), "obligations": obligations,
                 # Persisted apart from the cursor: re-evaluated at every start until clean.
                 "unresolved_days": days_state}
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_json(index_path, index)
        self.exit_reconciliation = summary

    def _recreate_exit_notice(self, key, commit, facts):
        closed = facts.get("closed_at")
        document = {"id": key, "kind": "EXIT", "state": "PENDING", "commit": dict(commit),
                    "created_at": time.time(), "released_at": time.time(), "recovered_after_restart": True,
                    "subject": f"[PAPER][RECOVERED] NIFTY {facts.get('direction', '')} exit - "
                               f"{facts.get('exit_reason') or 'PARTIAL'}",
                    "body": (f"Recovered exit notice: this paper exit is recorded in the position journal "
                             f"but its notice was never stored before a restart.\n"
                             f"Position: {commit.get('position_id')} {facts.get('symbol', '')}\n"
                             f"Remaining quantity: {commit.get('remaining_quantity')}\n"
                             f"Exit premium: {facts.get('exit_premium')}\n"
                             f"Closed at: {closed or 'partial exit'}\n"
                             f"Realised P&L: {facts.get('realised_pnl')}")}
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_json(self.root / f"{key}.json", document)
        self.restart_resolutions.append((key, "MISSING", "EXIT_NOTICE_RECREATED"))

    def _write_record(self, document):
        """One new record, under the record cap; runs on the storage worker. A
        retained notice is released from retry only by its own successful write."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / (document["id"] + ".json")
        if not path.exists():
            if self._open_records() >= self.capacity:
                self.fault = "OUTBOX_SATURATED"
                if document.get("kind") != "ENTRY":
                    self._lose(document, "OUTBOX_SATURATED")     # refused: reported, never resent
                return False
            atomic_json(path, document)
        self.unpersisted.pop(document["id"], None)
        return True

    def _open_records(self):
        """Unfinished records. An unreadable record is skipped here (the sweep reports
        it as a storage fault) so one corrupt file cannot refuse every new notice."""
        count = 0
        for path in self.root.glob("*.json"):
            try:
                doc = _read(path)
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("state") not in FINISHED:
                count += 1
        return count

    def _persist(self, document, timeout=.1):
        # rc-.9: an ordinary notice is owed. It is registered BEFORE its write and
        # released only by that write's own success (_write_record), so a failed write
        # can never leave a window in which nothing records it (no false HEALTHY).
        # A refused entry is withdrawn instead (no position, nothing owed).
        owed = document.get("kind") != "ENTRY" and not self.stopping.is_set()
        registered = owed and self._retain(document)
        receipt = []
        accepted = self.io.call(lambda: self._write_record(document), timeout, False, critical=True,
                                receipt=receipt)
        if owed and accepted is not True:
            if receipt and receipt[0] in ("DROPPED", "REJECTED"):
                # Existing contract: a notice refused at admission is reported and never
                # queued or sent later. rc-.9: it is recorded as LOST in an episode.
                self._lose(document, "QUEUE_SATURATED_NOTICE_REFUSED")
            elif not registered and document["id"] not in self.lost_ids:
                self._lose(document, "NOTICE_LOST_RETAIN_LIMIT")
        return accepted

    def _lose(self, document, cause):
        """A notice that will never be stored or sent: listed in the episode, which
        then resolves only by owner acknowledgement of its exact id (OF6/OF10)."""
        self.unpersisted.pop(document["id"], None)
        self.lost_ids.add(document["id"])
        self._storage_failure(cause, document["id"])
        with self.fault_lock:
            self.storage_fault["lost"].append({"id": document["id"], "subject": document.get("subject")})
            self.fault_dirty = True

    def _retain(self, document):
        """Keep an owed notice for retry until its own write succeeds. False when the
        bound is reached (the caller then records it as lost if its write fails)."""
        if document["id"] in self.lost_ids:
            return False
        if document["id"] in self.unpersisted:
            return True
        if len(self.unpersisted) >= RETAIN_LIMIT:
            return False
        self.unpersisted[document["id"]] = document
        return True

    def _retry_unpersisted(self, rows):
        """Re-store retained notices and unwritten delivery outcomes (rc-.9)."""
        on_disk = {doc.get("id") for _, doc in rows}
        for key, document in list(self.unpersisted.items()):
            if key in on_disk:
                self.unpersisted.pop(key, None)          # a late write landed
            elif self.io.idle():
                self.io.call_if_idle(lambda d=document: self._write_record(d), .2, background=True)
        for key, (path, document) in list(self.finals.items()):
            if not self.io.idle():
                break

            def rewrite(p=path, d=document, k=key):
                atomic_json(p, d)
                self.finals.pop(k, None)
                return True
            self.io.call_if_idle(rewrite, .2, background=True)

    def _withdraw_or_correct(self, key):
        """PR01: one ordered storage job, independent of any caller deadline. It runs
        after the intent's own persist (single FIFO worker), whenever that finishes."""
        self.withdrawn.add(key)
        self.released.pop(key, None)
        self.holds.pop(key, None)
        path = self.root / (key + ".json")
        label = getattr(self._dispatch_local, "entry_label", "")
        def job():
            try:
                doc = _read(path)
            except FileNotFoundError:
                return True                     # never persisted: nothing can be sent
            if doc.get("state") in ("PENDING", "HELD"):
                doc.update(state="WITHDRAWN", withdrawn_reason="ENTRY_NOT_AUTHORIZED")
                atomic_json(path, doc)
                return True
            if doc.get("state") in ("WITHDRAWN", "EXPIRED"):
                return True
            notice = {"id": uuid.uuid4().hex, "state": "PENDING", "created_at": time.time(),
                      "subject": f"OPS: paper trade NOT opened {label} - disregard the setup email".strip(),
                      "body": "The engine refused this paper entry after its setup email was queued "
                              "(entry gate: remote delivery not confirmed in time). No paper position "
                              "exists. Report only; not a trade instruction.",
                      "corrects": key}
            self.root.mkdir(parents=True, exist_ok=True)
            atomic_json(self.root / (notice["id"] + ".json"), notice)
            return True
        self.io.call(job, .1, False, critical=True)

    def _dispatch(self, subject, body):
        key = uuid.uuid4().hex
        entry = getattr(self._dispatch_local, "entry", False)
        commit = getattr(self._dispatch_local, "commit", None)
        when = getattr(self._dispatch_local, "when", None)
        self._dispatch_local.commit = self._dispatch_local.when = None
        gated = self.durable_intent and not entry and commit is not None and when is not None
        held = (entry and self.durable_intent) or gated
        document = {"id": key, "subject": subject, "body": body,
                    "state": "HELD" if held else "PENDING", "created_at": time.time()}
        self.mine.add(key)
        if held and commit is not None:
            document["commit"] = commit
        if gated:
            # 24 Oct: an exit notice is an obligation of its durable transition, with a
            # deterministic id (one per transition, never duplicated).
            key = obligation_id(commit)
            self.mine.add(key)
            document.update(id=key, kind="EXIT")
            self.holds[key] = when
            self.obligations[key] = document
            accepted = self._persist_obligation(key, document)
            self._dispatch_local.results = [DeliveryResult("outbox", False, 0,
                "HELD" if accepted is True else "OBLIGATION_QUEUED")]
            return accepted is True          # released when the exit is durable
        if entry:
            document["kind"] = "ENTRY"
            # PR01: bound before persistence, so a late persist is still withdrawn.
            self._dispatch_local.entry_key = key
        accepted = self._persist(document, ENTRY_PERSIST_DEADLINE if held else .1)
        self._dispatch_local.results = [DeliveryResult("outbox", False, 0,
            ("HELD" if held else "QUEUED") if accepted else "PERSISTENCE_FAILED")]
        if gated:
            return accepted is True          # queued; released when the exit is durable
        if held:
            # Authorization = a durable record, never an SMTP receipt. Delivery
            # health is checked before the entry (healthy()), not per message.
            return accepted is True and self.healthy()
        # Preserve require_remote: never reinterpret queued as remote delivery.
        if self.settings.alerts.require_remote:
            until = time.monotonic() + .5
            while accepted and time.monotonic() < until:
                with self.receipt_lock:
                    receipt = self.receipts.pop(key, None)
                if receipt is not None:
                    self._dispatch_local.results = receipt
                    remote = [r for r in receipt if r.channel != "console"]
                    return bool(remote) and all(r.delivered for r in remote) and self.healthy()
                self.stopping.wait(.01)
            return False  # still pending, not an acknowledged remote delivery
        return bool(accepted)

    # ------------------------------------------------------------------ sender
    def _scan(self):
        """rc-.9: an unreadable or malformed record is a storage fault (episode), but
        it no longer stops the sweep: every other notice is still delivered. A record
        briefly locked by a concurrent replace is retried; locked for LOCKED_SWEEPS
        sweeps in a row, it is a fault too."""
        if not self.root.exists():
            return []
        rows = []
        for path in self.root.glob("*.json"):
            try:
                doc = _read(path)
            except FileNotFoundError:
                continue                                  # moved or removed meanwhile
            except PermissionError:
                self.locked[path.name] = self.locked.get(path.name, 0) + 1
                if self.locked[path.name] >= LOCKED_SWEEPS:
                    self._storage_failure("RECORD_LOCKED", path.name)
                continue
            except (OSError, ValueError):
                self._storage_failure("UNREADABLE_RECORD", path.name)
                continue
            self.locked.pop(path.name, None)
            if (not isinstance(doc, dict) or not isinstance(doc.get("id"), str) or "state" not in doc
                    or not isinstance(doc.get("created_at"), (int, float))):
                self._storage_failure("UNREADABLE_RECORD", path.name)
                continue
            rows.append((path, doc))
        return sorted(rows, key=lambda pair: pair[1]["created_at"])

    def _release_committed(self, rows):
        """HELD -> PENDING once the described position transition is durable."""
        held = {doc["id"]: (path, doc) for path, doc in rows if doc.get("state") == "HELD"}
        for key, when in list(self.holds.items()):
            if key in self.withdrawn or key not in held:
                continue
            try:
                ready = bool(when())
            except Exception:
                ready = False
            if not ready:
                continue
            path, doc = held[key]
            if doc.get("kind") == "ENTRY":
                # SR2 (24 Oct): the entry is committed, so its notice is owed from now.
                # Counted before the HELD -> PENDING write, which may complete late.
                self.released.setdefault(key, time.monotonic())

            def release(p=path, k=key):
                done = self._transition(p, ("HELD",), {"state": "PENDING", "released_at": time.time()})
                if done is True:
                    self.holds.pop(k, None)     # bookkeeping owned by the write itself
                return done
            self.io.call_if_idle(release, .2, background=self.durable_intent)

    def _retry_failed(self, rows):
        """Recoverable: a send that FAILED (SMTP refused or raised after its own
        attempts) is retried with backoff. SENDING is never retried (ambiguous)."""
        now = time.time()
        for path, doc in rows:
            if doc.get("state") != "FAILED":
                continue
            tries = doc.get("retries", 0)
            if tries >= len(RETRY_DELAYS) or now - doc.get("failed_at", 0) < RETRY_DELAYS[tries]:
                continue
            self.io.call_if_idle(lambda p=path, t=tries: self._transition(p, ("FAILED",), {
                "state": "PENDING", "retries": t + 1}), .2, background=self.durable_intent)

    def _run(self):
        first = True
        while not self.stopping.wait(.1):
            # call_if_idle (recovery 2026-10-21): after a storage or delivery fault the
            # lanes stay faulted (entries stay closed) but later alerts are still
            # delivered once the stuck job has finished, instead of never.
            # 23 Oct storage fix (recoverable): the sweep is housekeeping; a slow
            # OneDrive read is retried next loop instead of faulting the outbox.
            rows = (self.io.call(self._scan, .2, None, background=self.durable_intent) if first
                    else self.io.call_if_idle(self._scan, .2, None, background=self.durable_intent))
            if rows is not None:
                self.open_records = sum(1 for _, doc in rows if doc.get("id") in self.mine
                                        and doc.get("id") not in self.withdrawn
                                        and doc.get("state") in ("HELD", "PENDING", "SENDING"))
                self.scans += 1
            scanned = rows is not None
            rows = rows or []
            if self.durable_intent:
                self._retry_obligations(rows)       # idempotent: the write checks existence
                self._release_committed(rows)
                self._retry_failed(rows)
            if scanned:
                self._retry_unpersisted(rows)       # idempotent: the write checks existence
                self._track_episode()
            self._record_fault_state()
            self._submit_claimed()
            for path, doc in rows:
                if doc["state"] != "PENDING" or not self.delivery.idle() or self.claimed:
                    continue
                if doc["id"] in self.withdrawn:
                    # PR01: a refused entry's late-persisted intent is never sent.
                    self.io.call_if_idle(lambda p=path: self._transition(p, ("PENDING",), {
                        "state": "WITHDRAWN", "withdrawn_reason": "ENTRY_NOT_AUTHORIZED"}), .2, background=self.durable_intent)
                    continue
                released_entry = doc.get("kind") in ("ENTRY", "EXIT") and "released_at" in doc
                age = time.time() - doc["created_at"]
                # A delayed entry email must not look like a current entry.
                if not released_entry and ("ENTRY" in doc["subject"].upper() or " SETUP - " in doc["subject"].upper()) and age > 20:
                    if self.io.call_if_idle(lambda p=path: self._transition(p, ("PENDING",), {"state": "EXPIRED"}), .2,
                                            background=self.durable_intent) is True:
                        self.fault = "ENTRY_NOTIFICATION_EXPIRED"
                    continue
                doc["state"] = "SENDING"
                recovered = bool(doc.get("recovered_after_restart"))
                if released_entry and (age > 20 or recovered):
                    # Recoverable policy: the transition IS recorded; say the notice is late.
                    note = ", recovered after an engine restart" if recovered else ""
                    doc["subject"] = f"[DELAYED {age:.0f}s{note}] " + doc["subject"]
                    doc["body"] = (f"This notification was delayed {age:.0f} s{note}. The paper position "
                                   "changed when its transition was recorded, not when this arrived.\n\n"
                                   + doc["body"])
                claim = {"state": "SENDING"}
                if self.durable_intent:
                    claim["send_protocol"] = SEND_PROTOCOL

                def claim_job(p=path, d=deepcopy(doc), changes=claim):
                    # SR1 (24 Oct): the claim's receipt is recorded by the write itself, so
                    # a claim that completes after the caller's deadline is still sent.
                    done = self._transition(p, ("PENDING",), changes)
                    if done is True:
                        d.update(changes)
                        self.claimed[d["id"]] = (p, d)
                    return done
                self.io.call_if_idle(claim_job, .2, background=self.durable_intent)
                self._submit_claimed()
            first = False

    def _submit_claimed(self):
        """Submit SMTP exactly once for each acknowledged claim, in claim order."""
        while self.claimed and self.delivery.idle():
            key = next(iter(self.claimed))
            path, doc = self.claimed.pop(key)

            def deliver(p=path, d=doc):
                # Runs entirely on the delivery worker, so a send that outlives the
                # caller's deadline still records its real outcome (no stale SENDING).
                if self.durable_intent:
                    # Durable pre-send stamp: after a crash, a SENDING record without it
                    # provably never reached SMTP; with it, delivery is ambiguous.
                    d["smtp_started_at"] = time.time()
                    try:
                        stamped = self._transition(p, ("SENDING",), {"smtp_started_at": d["smtp_started_at"]})
                    except Exception:
                        stamped = False
                    if stamped is not True:
                        self.fault = "SEND_STAMP_FAILED"
                        if stamped is False:
                            self._storage_failure("SEND_STAMP_FAILED", d["id"])
                        try:                                                    # never sent: retry later
                            reverted = self._transition(p, ("SENDING",), {"state": "PENDING"})
                        except Exception:
                            reverted = False
                        if reverted is False:
                            # rc-.9: not left SENDING for the run; rewritten PENDING later.
                            retry = {k: v for k, v in d.items() if k != "smtp_started_at"}
                            self.finals[d["id"]] = (p, dict(retry, state="PENDING"))
                        return []
                results = [n.send(d["subject"], d["body"]) for n in self.notifiers if n.configured()]
                d["results"] = [{"channel": r.channel, "delivered": r.delivered,
                                 "attempts": r.attempts, "error": r.error} for r in results]
                d["state"] = "DELIVERED" if results and all(r.delivered for r in results) else "FAILED"
                if d["state"] == "FAILED":
                    self.fault = "DELIVERY_FAILED"
                    d["failed_at"] = time.time()
                else:
                    self.last_delivered_at = time.monotonic()
                    self.delivered_seq = next(EVENTS)
                    self.released.pop(d["id"], None)
                try:
                    atomic_json(p, d)
                except Exception:
                    # rc-.9: SMTP has returned but its outcome is not on disk (a
                    # restart would read SENDING). Kept and rewritten; never resent.
                    self.finals[d["id"]] = (p, deepcopy(d))
                    self._storage_failure("RECORD_OUTCOME_UNWRITTEN", d["id"])
                with self.receipt_lock:
                    self.receipts[d["id"]] = results
                    while len(self.receipts) > self.capacity:
                        self.receipts.pop(next(iter(self.receipts)))
                    self.send_outcomes[d["id"]] = d["state"]
                    while len(self.send_outcomes) > self.capacity:
                        self.send_outcomes.pop(next(iter(self.send_outcomes)))
                return results
            results = self.delivery.call_if_idle(deliver, 10, default=None)
            if results is None:
                self.late_sends.add(doc["id"])
                self.fault = "DELIVERY_DEADLINE_UNKNOWN"
                return  # the worker finalizes the record when SMTP returns

    def recovered_delivery_fault(self):
        """3 Nov (recoverable): a slow SMTP send is latency, not a lost notice, when
        it is the ONLY fault this run (outbox and both lanes), every send that missed
        its deadline is recorded DELIVERED, a send admitted after the fault also
        succeeded, and nothing is left unsent or unstored. Then the shutdown reports
        it as recovered instead of faulted. Anything else (unknown outcome, evicted
        outcome, any other code) returns None and stays a fault."""
        if not self.durable_intent or self.storage_fault_open() or self.fault_unrecorded():
            return None
        if (self.fault_codes != {"DELIVERY_DEADLINE_UNKNOWN"} or self.io.fault_codes
                or self.delivery.fault_codes != {"DEADLINE_EXCEEDED"}):
            return None
        if not (self.delivery.finished() and self.delivery.recovered() and self.delivered_seq > self.fault_seq):
            return None
        if self.obligations or self.unpersisted or self.finals or self.claimed:
            return None
        with self.receipt_lock:
            if not self.late_sends or any(self.send_outcomes.get(i) != "DELIVERED" for i in self.late_sends):
                return None
        return {"lane": "outbox-delivery", "fault": self._fault, "fault_events": self.delivery.faults,
                "late_deliveries": len(self.late_sends)}

    def close(self, drain=0.0):
        """Stop the sender. Strict: drained and never faulted (unchanged).

        24 Oct (recoverable): `drain` seconds first let this run's queued
        notifications (the daily summary is sent just before shutdown) finish on
        the running sender, so an SMTP send is not cut off mid-way. The wait ends
        early once a fresh sweep finds none unfinished and delivery is idle.
        `drain_report` says honestly what was left: it never claims delivery."""
        deadline = time.monotonic() + drain
        mark = self.scans
        while time.monotonic() < deadline and self.worker.is_alive():
            if self.scans > mark + 1 and not self.open_records and self.delivery.idle():
                break
            time.sleep(.05)
        self.stopping.set()
        self.worker.join(1)
        drained = [self.io.close(1), self.delivery.close(1), not self.worker.is_alive()]
        # rc-.9: the episode's final state (with what is still unstored) is recorded
        # once more; if this fails too, the safety close marker still carries it.
        self._track_episode_pending()
        if self.fault_dirty and self.fault_lane.idle():
            self._record_fault_state(wait=1)
        self.fault_lane.close(1)
        sending = self.delivery.active_since is not None
        finished = self.io.finished() and self.delivery.finished() and not self.worker.is_alive()
        drained_all = finished and not self.open_records and not sending
        recovered = self.recovered_delivery_fault() if drained_all else None
        self.drain_report = {"drained": drained_all,
                             "unfinished_notifications": self.open_records, "send_in_progress": sending,
                             "faulted": recovered is None and bool(self._fault or self.io.fault or self.delivery.fault
                                                                   or self.storage_fault_open()),
                             "storage_fault": (self.storage_fault or {}).get("id") if self.storage_fault_open() else None}
        if recovered is not None:
            self.drain_report["recovered_faults"] = [recovered]
        return all(drained) and not self.fault and not self.storage_fault_open()
