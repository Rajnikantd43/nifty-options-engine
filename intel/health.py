"""Read-only view of the trading session's heartbeat (data/runtime_status.json).

The collector never writes this file and never imports the runner. It only
reads it to decide whether low-priority network polling should pause:

  NOT_RUNNING  file absent, stale (> max_age) or running=false -> polling allowed
  HEALTHY      running, fresh, storage healthy, feed CONNECTED  -> polling allowed
  UNHEALTHY    running and fresh, but storage unhealthy or feed not CONNECTED
               -> network polling pauses (the trading session has priority)
  UNKNOWN      file present but unreadable/malformed -> network polling pauses
  RISK_FAULT   rc-.10: the risk worker is dead or holds a persisted critical fault.
               Not contention: backing off cannot help, so polling continues
               (26 Oct: a crashed worker paused 7 sources for six hours).
"""

import json
from datetime import datetime
from pathlib import Path

PAUSE_STATES = ("UNHEALTHY", "UNKNOWN")


def trading_health(path: Path | None, now: datetime, max_age_seconds: float = 300) -> tuple[str, str]:
    if path is None:
        return "NOT_RUNNING", "no status file configured"
    path = Path(path)
    if not path.exists():
        return "NOT_RUNNING", "no status file"
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(status["timestamp"])
        if stamp.tzinfo is None:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        return "UNKNOWN", "status file unreadable"
    if (now - stamp).total_seconds() < -5:
        return "UNKNOWN", "engine heartbeat from future"
    if status.get("running") is not True or (now - stamp).total_seconds() > max_age_seconds:
        return "NOT_RUNNING", "trading session not running"
    safety = status.get("position_monitor", {})
    risk_failed = bool(safety) and (safety.get("worker_alive") is False
                                    or (safety.get("risk_worker_fault") or {}).get("state") == "OPEN")
    if safety and not safety.get("healthy", False) and not risk_failed:
        return "UNHEALTHY", "position monitoring degraded"
    if status.get("storage_healthy") is not True:
        return "UNHEALTHY", "trading storage unhealthy"
    if status.get("feed") != "CONNECTED":
        return "UNHEALTHY", "trading feed not connected"
    if risk_failed:
        return "RISK_FAULT", "risk worker failed (not contention): polling continues"
    return "HEALTHY", "ok"
