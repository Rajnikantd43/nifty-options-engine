"""Atomic JSON artifacts and durable shadow lifecycle records."""
import json
import os
import tempfile
import time
from pathlib import Path
from datetime import datetime, timezone


# data/ lives under OneDrive on the owner's PC: sync, antivirus or a dashboard read can
# hold a file for a moment, and Windows then refuses os.replace with PermissionError.
# Same bounded retry as app.utils.runtime_status.write_status (2026-10-12 incidents).
_REPLACE_RETRY_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)


def atomic_json(path, value, sleep=time.sleep):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(value, indent=2, sort_keys=True, allow_nan=False)
    fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        for delay in _REPLACE_RETRY_SECONDS:
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                sleep(delay)
        os.replace(temp, path)               # final attempt: errors propagate
    finally:
        if os.path.exists(temp): os.unlink(temp)


class ShadowLedger:
    def __init__(self, root, run_id):
        self.root, self.run_id = Path(root), run_id

    def record(self, cycle_id, state, **details):
        """Best-effort lifecycle bookkeeping. Returns False instead of raising: it is
        called from the engine's cycle (submit) and from the shadow worker's error
        handler, where an exception would skip the cycle or end the worker thread."""
        path = self.root / self.run_id / (cycle_id + ".json")
        try:
            prior = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            atomic_json(path, dict(prior, run_id=self.run_id, cycle_id=cycle_id,
                                  state=state, updated_at=datetime.now(timezone.utc).isoformat(), **details))
            return True
        except (OSError, ValueError):
            return False

    def interrupt_prior(self):
        # Called only once the trading session lock is held. Old work cannot be
        # safely replayed: remote requests may already have consumed their budget.
        for path in self.root.glob("*/*.json"):
            if path.parent.name == self.run_id: continue
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                if doc.get("state") in ("PENDING", "RUNNING"):
                    doc.update(state="INTERRUPTED", reason="Previous session ended before completion; no automatic remote replay")
                    atomic_json(path, doc)
            except (ValueError, OSError):
                continue
