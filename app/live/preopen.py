"""Pre-open gate artifact: a signed, same-day PASS required before every new REAL entry (rc-.42).

`scripts/preopen_gate.py` (a persistent Windows scheduled task) checks the broker, the release and
the configuration before the session and writes `data/<day>/preopen_gate.json`. The live executor
verifies that file before every new real entry; anything other than a valid PASS for today blocks
the entry. Exits, exchange stops, loss limits and reconciliation never read it.

Integrity:
* HMAC-SHA256 over the canonical payload with a per-machine key kept OUTSIDE the project and its
  OneDrive folder (%LOCALAPPDATA%\\NiftyEngine\\preopen_gate.key). Only the gate creates the key;
  the engine only reads it. A missing key means no valid artifact.
* Written atomically (temp file in the same folder, flush + fsync, os.replace with retries), so a
  reader sees the old file or the complete new one, never a partial write.
* Bound to the day (IST), to the code the engine is running (hashes of the tracked files), and to
  the effective repricing switch and capital allocation. A file from another day, a future clock,
  another release or another configuration is rejected.
The gate never reads, writes or removes LIVE_STOP's state beyond recording whether it exists.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = 1
ARTIFACT = "preopen_gate.json"
KEY_ENV = "NIFTY_PREOPEN_KEY_FILE"        # tests and a non-default install may point elsewhere
# The code the PASS was issued for: a change to any of these after the gate ran invalidates it.
TRACKED_FILES = ("app/live/executor.py", "app/live/orders.py", "app/live/preopen.py",
                 "app/config/settings.py", "app/engine/runner.py")
EARLIEST_ISSUE = dtime(6, 0)              # an artifact issued before 06:00 IST is not today's pre-open check
FUTURE_TOLERANCE = timedelta(minutes=2)   # created_at later than now by more = clock mismatch


def default_key_path() -> Path:
    override = os.environ.get(KEY_ENV)
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "NiftyEngine" / "preopen_gate.key"


def load_key(path: Path) -> bytes | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data if len(data) >= 32 else None


def load_or_create_key(path: Path) -> bytes:
    """Gate only. Never printed or logged."""
    key = load_key(path)
    if key is not None:
        return key
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(key)
    # Codex 13 Nov: Windows can hold the target briefly; retry, then fail (the caller writes no
    # artifact, so the engine stays blocked).
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    else:
        raise OSError("pre-open gate key could not be written")
    stored = load_key(path)
    if stored is None:
        raise OSError("pre-open gate key unreadable after writing")
    return stored


def canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def sign(payload: dict[str, Any], key: bytes) -> str:
    return hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()


def file_hashes(root: Path) -> dict[str, str]:
    out = {}
    for rel in TRACKED_FILES:
        try:
            out[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            out[rel] = "MISSING"
    return out


def artifact_path(data_dir: Path, day: str) -> Path:
    return data_dir / day / ARTIFACT


def write_artifact(path: Path, payload: dict[str, Any], key: bytes) -> None:
    """Atomic: readers see the previous file or the complete new one."""
    document = {"payload": payload, "signature": sign(payload, key)}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(document, indent=1, sort_keys=True, default=str))
        handle.flush()
        os.fsync(handle.fileno())
    for attempt in range(20):           # Windows: a reader can hold the target briefly
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    raise OSError(f"{path.name} could not be replaced")


def read_artifact(path: Path) -> dict[str, Any] | None:
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
        except (OSError, ValueError):
            return {"_unreadable": True}
    return {"_unreadable": True}


def verify(path: Path, key: bytes | None, now: datetime, *, root: Path, reprice_enabled: bool,
           capital_allocation: float, running_code: dict[str, str] | None = None) -> str | None:
    """None when `path` is a valid PASS for `now`'s day; otherwise the reason entries are blocked.

    `running_code` (Codex 13 Nov): the tracked-file hashes the ENGINE captured when it started. The
    PASS must have been issued for exactly that code, so an engine still running an older release
    after a deploy (no restart) never accepts a gate run against the new files on disk."""
    if key is None:
        return "pre-open gate key missing (the gate has never run on this machine)"
    document = read_artifact(path)
    if document is None:
        return f"no pre-open gate PASS for {now.date().isoformat()}"
    # Codex 13 Nov: valid JSON that is not an object ([], "x", 3) is malformed, never a crash.
    if (not isinstance(document, dict) or document.get("_unreadable")
            or not isinstance(document.get("payload"), dict)):
        return "pre-open gate artifact unreadable or malformed"
    payload, signature = document["payload"], str(document.get("signature") or "")
    if not hmac.compare_digest(sign(payload, key), signature):
        return "pre-open gate artifact signature invalid"
    if payload.get("schema") != SCHEMA:
        return "pre-open gate artifact schema mismatch"
    day = now.date().isoformat()
    if payload.get("day") != day:
        return f"pre-open gate artifact is for {payload.get('day')}, not {day}"
    try:
        created = datetime.fromisoformat(str(payload.get("created_at")))
    except ValueError:
        return "pre-open gate artifact time invalid"
    if created.tzinfo is None:
        return "pre-open gate artifact time has no timezone"
    created = created.astimezone(now.tzinfo) if now.tzinfo else created
    if created.date().isoformat() != day or created.time() < EARLIEST_ISSUE:
        return "pre-open gate artifact was not issued this morning"
    if created - now > FUTURE_TOLERANCE:
        return "pre-open gate artifact is from the future (clock mismatch)"
    if payload.get("status") != "PASS":
        failed = [name for name, check in (payload.get("checks") or {}).items()
                  if not (isinstance(check, dict) and check.get("ok"))]
        return "pre-open gate FAILED: " + (", ".join(failed) or str(payload.get("status")))
    if bool(payload.get("reprice_enabled")) != bool(reprice_enabled):
        return "pre-open gate was issued for a different repricing setting"
    if float(payload.get("capital_allocation", -1)) != float(capital_allocation):
        return "pre-open gate was issued for a different capital allocation"
    current = file_hashes(root)
    if payload.get("code") != current:
        changed = sorted(k for k in current if (payload.get("code") or {}).get(k) != current[k])
        return "engine code changed since the pre-open gate ran: " + ", ".join(changed)
    if running_code is not None and running_code != current:
        changed = sorted(k for k in current if running_code.get(k) != current[k])
        return ("the running engine's code differs from the files on disk (restart after a deploy): "
                + ", ".join(changed))
    return None
