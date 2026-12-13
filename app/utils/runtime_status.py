"""Atomic, credential-free runtime heartbeat and Windows idle-sleep prevention."""
import ctypes
import json
import logging
import math
import os
import time
import threading
from contextlib import contextmanager

LOGGER = logging.getLogger("nifty.heartbeat")


def unserialisable_paths(value, path="$", limit=5):
    """Where a payload breaks json.dumps(allow_nan=False): NaN/inf floats or foreign types."""
    found = []

    def walk(v, p):
        if len(found) >= limit:
            return
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, f"{p}.{k}")
        elif isinstance(v, (list, tuple)):
            for i, x in enumerate(v):
                walk(x, f"{p}[{i}]")
        elif isinstance(v, float) and not math.isfinite(v):
            found.append(f"{p}={v!r}")
        elif not isinstance(v, (str, int, float, bool, type(None))) and not hasattr(v, "isoformat"):
            found.append(f"{p}:{type(v).__name__}")
    walk(value, path)
    return found

# On Windows, replacing a file fails with PermissionError while any other process
# (dashboard, watchers, the intel health check, OneDrive sync, antivirus) has it
# open, even briefly. Three such failures on 2026-10-12 each blocked entries
# until the next heartbeat. A short bounded retry absorbs the momentary lock;
# a persistent failure still raises so callers fail closed as before.
_REPLACE_RETRY_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)


def _iso(value):
    # 16 Oct: feed.health() datetimes made every heartbeat raise TypeError, so entries
    # were blocked all morning. Dates become ISO text; anything else still fails closed.
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def write_status(path, payload, sleep=time.sleep):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload, indent=2, allow_nan=False, default=_iso), encoding='utf-8')
    for delay in _REPLACE_RETRY_SECONDS:
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            sleep(delay)
    os.replace(temporary, path)              # final attempt: errors propagate


class HeartbeatWriter:
    """One latest-value slot and one worker; slow disk never holds the trading loop.

    Payload ownership transfers on submit. Intermediate heartbeats may coalesce,
    but journal rows never use this worker. Close drains the final stopped status.
    """
    def __init__(self, path, writer=write_status, clock=time.monotonic, max_lag=30.0):
        self.path, self.writer, self.clock, self.max_lag = path, writer, clock, max_lag
        self._condition = threading.Condition()
        self._pending = None
        self._active_since = None
        self._closing = False
        self._last_success = None
        self._error = None
        self._coalesced = 0
        self._duration = None
        self._thread = threading.Thread(target=self._run, name="runtime-heartbeat", daemon=True)
        self._thread.start()

    def submit(self, payload):
        with self._condition:
            if self._closing:
                return False
            if self._pending is not None:
                self._coalesced += 1
            self._pending = (payload, self.clock())
            self._condition.notify()
            return True

    def status(self):
        with self._condition:
            now = self.clock()
            oldest = self._active_since
            if self._pending is not None:
                oldest = min(oldest, self._pending[1]) if oldest is not None else self._pending[1]
            lag = max(0, now - oldest) if oldest is not None else 0.0
            return {"healthy": self._error is None and lag <= self.max_lag,
                    "pending": self._pending is not None, "writing": self._active_since is not None,
                    "lag_seconds": round(lag, 3), "last_error": self._error,
                    "write_duration_seconds": self._duration, "coalesced": self._coalesced}

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending is not None or self._closing)
                if self._pending is None and self._closing:
                    return
                payload, queued = self._pending
                self._pending = None
                self._active_since = queued
            started = self.clock()
            error = None
            try:
                self.writer(self.path, payload)
            except Exception as exc:
                error = type(exc).__name__
                if error != self._error:            # log each new failure once, not every 5 s
                    where = unserialisable_paths(payload) if isinstance(exc, (ValueError, TypeError)) else []
                    LOGGER.error("Runtime heartbeat write failed (%s: %s)%s; entries blocked", error, exc,
                                 f" at {', '.join(where)}" if where else "")
            if error is None and self._error is not None:
                LOGGER.info("Runtime heartbeat write recovered")
            with self._condition:
                self._duration = round(self.clock() - started, 3)
                self._active_since = None
                self._error = error
                if error is None:
                    self._last_success = self.clock()

    def close(self, timeout=10.0):
        with self._condition:
            self._closing = True
            self._condition.notify()
        self._thread.join(timeout)
        return not self._thread.is_alive() and self._error is None


class CallBudget:
    """Persist attempted AI calls before sending; a restart cannot reset usage."""
    def __init__(self, path):
        self.path = path
        self.count = 0
        if path.exists():
            value = json.loads(path.read_text(encoding='utf-8'))['calls']
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError('Invalid persisted AI call count')
            self.count = value

    def reserve(self):
        write_status(self.path, {'calls': self.count + 1})
        self.count += 1


@contextmanager
def keep_awake():
    """Prevent automatic idle sleep while running; restore the prior state."""
    previous = None
    if os.name == 'nt':
        previous = ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        if not previous:
            raise OSError('Could not prevent automatic Windows sleep')
    try:
        yield
    finally:
        if previous:
            ctypes.windll.kernel32.SetThreadExecutionState(previous)
