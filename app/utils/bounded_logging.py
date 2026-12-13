"""Live-only bounded log fan-out; slow file/console handlers never own risk threads.

Log saturation is an observable fault, not a replacement for the durable journal
or alert outbox. A blocked handler cannot be killed by a Python thread deadline.

Stabilization 2026-10-22: `fault` stays sticky; `current_fault(recovery)` clears
for the paper "recoverable" entry policy once the sink is idle, a record has been
written after the latest fault and `recovery` seconds have passed.
"""
import copy
import logging
import queue
import threading
import time
from app.utils.deadline_lane import EVENTS


class BoundedLogging(logging.Handler):
    def __init__(self, capacity=2048):
        super().__init__()
        self.root = logging.getLogger()
        self.targets = list(self.root.handlers)
        self.queue = queue.Queue(capacity)
        self.stopping = threading.Event()
        self._fault = ""
        self.fault_at = None
        self.fault_seq = 0
        self.ok_seq = 0
        self.dropped = 0
        self.active_since = None
        for handler in self.targets:
            self.root.removeHandler(handler)
        self.root.addHandler(self)
        self.worker = threading.Thread(target=self._run, name="log-sink", daemon=True)
        self.worker.start()

    @property
    def fault(self):
        return self._fault

    @fault.setter
    def fault(self, code):
        if code:
            self.fault_at = time.monotonic()
            self.fault_seq = next(EVENTS)
        self._fault = code

    def current_fault(self, recovery):
        self.status()                       # refresh the active-handler deadline
        if not self._fault or recovery is None or self.active_since is not None:
            return self._fault
        if self.ok_seq <= self.fault_seq:
            return self._fault
        return self._fault if time.monotonic() - self.fault_at < recovery else ""

    def emit(self, record):
        try:
            self.queue.put_nowait(copy.copy(record))
        except queue.Full:
            self.dropped += 1
            self.fault = "LOG_QUEUE_SATURATED"

    def _run(self):
        while not self.stopping.is_set() or not self.queue.empty():
            try:
                record = self.queue.get(timeout=.05)
            except queue.Empty:
                continue
            self.active_since = time.monotonic()
            try:
                for handler in self.targets:
                    if record.levelno >= handler.level:
                        handler.handle(record)
                self.ok_seq = next(EVENTS)
            except Exception:
                self.fault = "LOG_HANDLER_FAILED"
            finally:
                self.active_since = None
                self.queue.task_done()

    def status(self):
        active = time.monotonic() - self.active_since if self.active_since else 0
        if active > 2:
            self.fault = "LOG_HANDLER_DEADLINE"
        return {"healthy": not self.fault, "fault": self.fault,
                "queued": self.queue.qsize(), "dropped": self.dropped,
                "active_seconds": active}

    def finish(self):
        self.stopping.set()
        self.worker.join(1)
        self.root.removeHandler(self)
        for handler in self.targets:
            self.root.addHandler(handler)
        return not self.worker.is_alive() and self.status()["healthy"]
