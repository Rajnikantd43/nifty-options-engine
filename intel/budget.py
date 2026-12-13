"""Persistent per-source API budget, checked and reserved BEFORE any request.

A restart cannot reset usage: the count lives on disk, written atomically before
the call is made (the same rule the AI layer's CallBudget follows).
"""

import json
from datetime import datetime
from pathlib import Path

from intel.fsutil import replace_with_retry


class ApiBudget:
    def __init__(self, path: Path, max_calls_per_day: int, min_spacing_seconds: float):
        self.path = Path(path)
        self.max_calls = max_calls_per_day
        self.spacing = min_spacing_seconds

    def _load(self, day: str):
        if self.path.exists():
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"))
                if state.get("day") == day and isinstance(state.get("calls"), int):
                    return state
            except (OSError, ValueError):
                # Unreadable budget: fail closed for today rather than risk overuse.
                return {"day": day, "calls": self.max_calls, "last_call_at": None, "corrupt": True}
        return {"day": day, "calls": 0, "last_call_at": None}

    def allow(self, now: datetime) -> tuple[bool, str]:
        state = self._load(now.date().isoformat())
        if state["calls"] >= self.max_calls:
            return False, "daily budget exhausted" if not state.get("corrupt") else "budget file unreadable"
        if state["last_call_at"]:
            gap = (now - datetime.fromisoformat(state["last_call_at"])).total_seconds()
            if gap < self.spacing:
                return False, "minimum spacing not reached"
        return True, "ok"

    def reserve(self, now: datetime) -> None:
        state = self._load(now.date().isoformat())
        state.update(calls=state["calls"] + 1, last_call_at=now.isoformat())
        state.pop("corrupt", None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        replace_with_retry(temporary, self.path)      # the dashboard reads this file
