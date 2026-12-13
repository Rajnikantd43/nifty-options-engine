"""Read-only, date-bounded quality profile for historical index OHLC files."""

import csv
import hashlib
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path

from research.download_history import HISTORY_DIR, in_session

IST_OFFSET = timedelta(hours=5, minutes=30)
SESSION_START = "09:15"
SESSION_END = "15:25"
BAR_MINUTES = 5


def profile_index(name: str, start: str, end: str, history_dir: Path | None = None):
    """Return bounded date -> OHLC rows and a fail-closed quality profile."""
    root = Path(history_dir) if history_dir is not None else HISTORY_DIR
    grouped: dict[str, dict[str, tuple]] = {}
    quality = {
        "symbol": name,
        "window": [start, end],
        "source_files": [],
        "rows_read": 0,
        "rows_used": 0,
        "invalid_rows": 0,
        "duplicate_timestamps": 0,
        "out_of_session_rows": 0,
        "sessions": {},
    }
    digest = hashlib.sha256()
    folder = root / "index"
    for path in sorted(folder.glob(f"{name}_5m_*.csv")) if folder.exists() else []:
        month = path.stem.rsplit("_", 1)[-1]
        if month < start[:7] or month > end[:7]:
            continue
        quality["source_files"].append(path.name)
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            required = {"timestamp", "open", "high", "low", "close"}
            if not required.issubset(reader.fieldnames or ()):
                raise ValueError(f"{path.name}: required OHLC columns missing")
            for row in reader:
                quality["rows_read"] += 1
                try:
                    timestamp = row["timestamp"]
                    row_day = date.fromisoformat(timestamp[:10]).isoformat()
                except (KeyError, TypeError, ValueError):
                    quality["invalid_rows"] += 1
                    continue
                if row_day < start or row_day > end:
                    continue
                try:
                    stamp = datetime.fromisoformat(timestamp)
                except ValueError:
                    quality["invalid_rows"] += 1
                    continue
                if (stamp.tzinfo is None or stamp.utcoffset() != IST_OFFSET or stamp.second
                        or stamp.microsecond or stamp.minute % BAR_MINUTES):
                    quality["invalid_rows"] += 1
                    continue
                if not in_session(timestamp):
                    quality["out_of_session_rows"] += 1
                    continue
                try:
                    values = tuple(float(row[key]) for key in ("open", "high", "low", "close"))
                    opening, high, low, close = values
                    if (any(not math.isfinite(value) or value <= 0 for value in values)
                            or high < max(opening, low, close) or low > min(opening, high, close)):
                        raise ValueError("invalid OHLC values")
                except (KeyError, TypeError, ValueError, OverflowError):
                    quality["invalid_rows"] += 1
                    continue
                bars = grouped.setdefault(row_day, {})
                if timestamp in bars:
                    quality["duplicate_timestamps"] += 1
                    continue
                bars[timestamp] = (timestamp, *values)
                quality["rows_used"] += 1
                digest.update(json.dumps((timestamp, *values), separators=(",", ":")).encode())
                digest.update(b"\n")

    first_slot = datetime.strptime(SESSION_START, "%H:%M")
    last_slot = datetime.strptime(SESSION_END, "%H:%M")
    slot_count = int((last_slot - first_slot).total_seconds() // (60 * BAR_MINUTES)) + 1
    expected = {(first_slot + timedelta(minutes=BAR_MINUTES * index)).strftime("%H:%M")
                for index in range(slot_count)}
    by_day = {}
    missing_total = 0
    complete_sessions = 0
    for day, bars in sorted(grouped.items()):
        by_day[day] = [bars[key] for key in sorted(bars)]
        missing = sorted(expected - {timestamp[11:16] for timestamp in bars})
        missing_total += len(missing)
        complete_sessions += not missing
        quality["sessions"][day] = {"bars": len(bars), "missing_slots": missing}

    session_count = len(by_day)
    quality.update({
        "session_count": session_count,
        "complete_sessions": complete_sessions,
        "missing_slot_count": missing_total,
        "complete_session_fraction": complete_sessions / session_count if session_count else None,
        "first_timestamp": next((bars[0][0] for bars in by_day.values() if bars), None),
        "last_timestamp": next((bars[-1][0] for bars in reversed(list(by_day.values())) if bars), None),
        "bounded_rows_sha256": digest.hexdigest(),
    })
    if not session_count or quality["invalid_rows"] or quality["duplicate_timestamps"]:
        quality["status"] = "BLOCKED"
    elif missing_total or quality["out_of_session_rows"]:
        quality["status"] = "WARN"
    else:
        quality["status"] = "READY"
    return by_day, quality