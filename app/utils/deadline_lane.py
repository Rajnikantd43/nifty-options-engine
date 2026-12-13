"""Bounded single-owner I/O lane. Timeout is a fault, never success or cancellation.

Python cannot cancel a blocked OS call. One daemon worker owns at most capacity
jobs. A deadline miss latches unhealthy, late results cannot authorize entries,
and shutdown reports incomplete rather than claiming a drain.

P0 2026-10-22 (PR03): `reserve` slots of the capacity admit only `reserved` jobs
(position transitions); ordinary jobs are shed first. A reserved job that still
finds the queue full is never dropped: it waits in an ordered overflow that the
worker runs only after every earlier-admitted job, and while the overflow is not
empty nothing new enters the queue, so admission order is preserved. The
overflow is itself bounded; a reserved job refused there is reported through
`receipt` so the caller can keep it as an unresolved obligation.

Stabilization 2026-10-22: `fault` is unchanged (sticky for the run: status,
shutdown drain and the CLEAN marker still see it). `current_fault(recovery)` is
a separate read used only by the paper "recoverable" entry policy: it clears
once the lane is idle, a job has completed successfully after the latest fault,
and `recovery` seconds have passed since that fault.
"""
from collections import deque
import itertools
import queue
import threading
import time

OVERFLOW_LIMIT = 1024
STUCK_SECONDS = 2.0       # a job running longer than this is stuck, not merely busy
# Ordering of fault and success events. Not time.monotonic(): on Windows it
# advances in ~15.6 ms steps, so a fault and a later success can compare equal.
EVENTS = itertools.count(1)


class DeadlineLane:
    def __init__(self, name, capacity=16, reserve=0, stuck_backlog=None, on_failure=None):
        self.name = name
        # 24 Oct (outbox health): called with the code of every failed job (IO_FAILED:
        # raised or returned False), at the moment it happens. Not for deadline misses
        # (latency) or admission refusals (the caller owns those via `receipt`).
        self.on_failure = on_failure
        self.capacity, self.reserve = capacity, min(reserve, capacity)
        # Queued jobs at which the lane counts as stuck (backed up), not merely busy.
        self.stuck_backlog = stuck_backlog or max(1, capacity // 2)
        self.queue = queue.Queue()      # admission is bounded below, under _admit
        self.overflow = deque()
        self._admit = threading.Lock()
        self._fault = ""
        self.fault_at = None      # monotonic time of the latest fault
        self.fault_seq = 0        # EVENTS order of the latest fault
        self.faults = 0           # fault events (a repeated code counts again)
        self.fault_codes = set()  # every code latched this run (`fault` keeps only the latest)
        self.ok_seq = 0         # EVENTS order of the latest successful job
        self.ok_admitted_seq = 0  # EVENTS order at which the latest successful job was admitted
        self.background_misses = 0  # background jobs that outlived their caller (no fault)
        self.slow_jobs = 0        # background jobs that ran longer than STUCK_SECONDS (SLOW_IO)
        self.active_since = None
        self.last_duration = 0.0
        self.dropped = 0          # ordinary jobs refused by a full queue (observable, never silent)
        self.overflowed = 0       # reserved jobs that waited in the ordered overflow
        self.rejected = 0         # reserved jobs refused because the overflow was exhausted
        self.closed = False
        self.worker = threading.Thread(target=self._run, name=name, daemon=True)
        self.worker.start()

    @property
    def fault(self):
        return self._fault

    @fault.setter
    def fault(self, code):
        if code:
            self.fault_at = time.monotonic()
            self.fault_seq = next(EVENTS)
            self.faults += 1
            self.fault_codes.add(code)
        self._fault = code

    def stuck(self):
        """A job has run longer than STUCK_SECONDS, or admission is backed up."""
        started = self.active_since
        running_long = started is not None and time.monotonic() - started > STUCK_SECONDS
        return running_long or self.queue.qsize() + len(self.overflow) >= self.stuck_backlog

    def finished(self):
        """The worker has exited, so every admitted job ran (drained). Independent of
        `fault`: a lane can drain completely after an earlier fault."""
        return self.closed and not self.worker.is_alive()

    def current_fault(self, recovery):
        """The latched fault unless the lane has verifiably recovered (see module doc).

        23 Oct (storage fix): a lane that is merely running a short job is not
        faulty; only a stuck job or a backlog keeps the fault, and a stuck lane is
        reported even without a latched fault."""
        if recovery is not None and not self.closed and self.stuck():
            return self._fault or "LANE_STUCK"
        if not self._fault:
            return ""
        if recovery is None or self.closed:
            return self._fault
        if self.ok_seq <= self.fault_seq:
            return self._fault
        return self._fault if time.monotonic() - self.fault_at < recovery else ""

    def recovered(self):
        """2 Nov: a job ADMITTED after the latest fault succeeded (the late finish of the
        job that missed its deadline does not count). Read at shutdown only; `fault`
        itself stays latched."""
        return bool(self._fault) and self.ok_admitted_seq > self.fault_seq

    def call(self, fn, timeout, default=None, critical=False, reserved=False, receipt=None,
             background=False, missed=None):
        """`receipt` (a list) gets one of QUEUED, OVERFLOW, DROPPED, REJECTED, REFUSED.

        `background` (23 Oct): housekeeping whose caller does not depend on the
        result (it retries next loop). Outliving its deadline is counted, not
        latched; a job that is truly stuck is still reported by stuck(). `missed`
        (24 Oct), when given, is returned instead of `default` for that case only,
        so a caller can tell "still running" from "refused" or "failed"."""
        receipt = receipt if receipt is not None else []
        if self.closed or (self.fault and not critical):
            receipt.append("REFUSED")
            return default
        done = threading.Event()
        box = []
        with self._admit:
            job = (fn, done, box, background, next(EVENTS))
            limit = self.capacity if reserved else self.capacity - self.reserve
            if not self.overflow and self.queue.qsize() < limit:
                self.queue.put_nowait(job)
                receipt.append("QUEUED")
            elif reserved and len(self.overflow) < OVERFLOW_LIMIT:
                self.overflow.append(job)
                self.overflowed += 1
                self.fault = "QUEUE_SATURATED"
                receipt.append("OVERFLOW")
            else:
                self.fault = "QUEUE_SATURATED"
                if reserved:
                    self.rejected += 1
                    receipt.append("REJECTED")
                else:
                    self.dropped += 1
                    receipt.append("DROPPED")
                return default
        if not done.wait(timeout):
            if background:
                self.background_misses += 1
                if missed is not None:
                    return missed
            else:
                self.fault = "DEADLINE_EXCEEDED"
            return default
        if not box or not box[0]:
            self.fault = "IO_FAILED"
            return default
        return box[1]

    def _failed(self, code):
        if self.on_failure is not None:
            try:
                self.on_failure(f"{self.name}:{code}")
            except Exception:
                pass                    # observability hook: never breaks the lane

    def idle(self):
        return self.active_since is None and self.queue.empty() and not self.overflow

    def call_if_idle(self, fn, timeout, default=None, background=False):
        """Recovery path for resumable work (data fetches, alert delivery): run only
        when no earlier job is still stuck in the worker. The latched fault is NOT
        cleared, so anything gated on `fault` (entries) stays closed for the run."""
        if self.closed or not self.idle():
            return default
        # The keyword only when used: strict callers see the unchanged call signature.
        extra = {"background": True} if background else {}
        return self.call(fn, timeout, default, critical=True, **extra)

    def _next(self):
        with self._admit:
            if self.overflow and self.queue.empty():
                return self.overflow.popleft(), False
        try:
            return self.queue.get(timeout=.1), True
        except queue.Empty:
            return None, False

    def _run(self):
        while True:
            job, from_queue = self._next()
            if job is None:
                if self.closed and not self.overflow:
                    return
                continue
            fn, done, box, background, admitted = job
            self.active_since = time.monotonic()
            try:
                value = fn()
                box.extend((True, value))
                if value is False:
                    self.fault = "IO_FAILED"
                    self._failed("IO_FAILED")
                else:
                    self.ok_seq = next(EVENTS)
                    self.ok_admitted_seq = max(self.ok_admitted_seq, admitted)
            except Exception:
                box.append(False)
                self.fault = "IO_FAILED"
                self._failed("IO_FAILED")
            finally:
                self.last_duration = time.monotonic() - self.active_since
                self.active_since = None
                if background and self.last_duration > STUCK_SECONDS:
                    # 24 Oct: a background job that ran past STUCK_SECONDS is genuine
                    # storage trouble, not latency: latch, then recover as usual.
                    self.slow_jobs += 1
                    self.fault = "SLOW_IO"
                done.set()
                if from_queue:
                    self.queue.task_done()

    def status(self):
        return {"healthy": not self.fault, "fault": self.fault,
                "queued": self.queue.qsize(), "capacity": self.capacity, "dropped": self.dropped,
                "reserve": self.reserve, "overflow": len(self.overflow),
                "overflowed": self.overflowed, "rejected": self.rejected, "fault_events": self.faults,
                "background_misses": self.background_misses, "slow_jobs": self.slow_jobs,
                "stuck": self.stuck(),
                "fault_age_seconds": time.monotonic() - self.fault_at if self.fault_at else None,
                "active_seconds": time.monotonic() - self.active_since if self.active_since else 0,
                "last_duration_seconds": self.last_duration}

    def close(self, timeout=1):
        self.closed = True
        self.worker.join(timeout)
        return not self.worker.is_alive() and not self.fault
