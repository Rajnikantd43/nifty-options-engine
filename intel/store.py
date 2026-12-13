"""Append-only, restart-safe point-in-time store (JSON lines).

Layout: <data_dir>/<source>/<YYYY-MM-DD>.jsonl, the day being the IST date the
record was COLLECTED. Lines are never rewritten or deleted. A changed
observation of the same thing is a new line with a new `revision`; an identical
(source, record_id, revision) is skipped as a duplicate. A torn final line from
a crash is skipped on read and fenced off on the next write.

Timestamps (all ISO-8601 with an explicit offset; naive times are refused):
  source_time   when the source says the event happened / is scheduled
  observed_at   when this collector observed it
  available_at  when the information was verifiably public — ONLY when the source
                states it; otherwise None. Never inferred, never invented.
  collected_at  when the record was written
Missing values stay None.
"""

import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path

from app.utils.time_utils import IST

SCHEMA_VERSION = 2
MAX_PAYLOAD_BYTES = 16_384
STATUSES = ("OK", "UNAVAILABLE", "STALE", "INVALID")
COLLECTION_MODES = ("LIVE", "BACKFILL", "MANUAL", "DERIVED")
V1_FIELDS = ("source", "record_id", "schema_version", "source_time", "observed_at",
             "available_at", "collected_at", "revision", "freshness", "status",
             "provenance", "payload_sha256", "payload")
# v2 adds: how the record was obtained, whether it may be used in strict
# point-in-time research, and raw quality flags from the source/adapter.
FIELDS = V1_FIELDS + ("collection_mode", "pit_eligible", "quality_flags")
RETRY_SECONDS = (0.25, 0.5, 1.0)

# Convention (documented in docs/INTEL.md): for LIVE observations, available_at is
# set to observed_at — the information was verifiably available to us at that
# instant (it may have been public earlier; source_time keeps the provider's
# own time). MANUAL records carry available_at only when the source states a
# publication time. BACKFILL records never carry available_at and are never
# pit_eligible.


class QuietWindowError(RuntimeError):
    """A write was attempted inside the protected S3 window."""


class RecordError(ValueError):
    """A record failed validation and was not written."""


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def checksum(payload) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _iso(value, name, required):
    if value is None:
        if required:
            raise RecordError(f"{name} is required")
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise RecordError(f"{name} is not ISO-8601") from None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise RecordError(f"{name} must be timezone-aware")
    return value.isoformat()


def freshness(source_time, observed_at, stale_after_seconds):
    """Age of an observation. Future (scheduled) times are SCHEDULED, not fresh."""
    if source_time is None:
        return {"age_seconds": None, "state": "UNKNOWN"}
    age = (datetime.fromisoformat(observed_at) - datetime.fromisoformat(source_time)).total_seconds()
    if age < 0:
        return {"age_seconds": round(age, 1), "state": "SCHEDULED"}
    if stale_after_seconds is None:
        return {"age_seconds": round(age, 1), "state": "UNKNOWN"}
    return {"age_seconds": round(age, 1),
            "state": "FRESH" if age <= stale_after_seconds else "STALE"}


def make_record(source, record_id, payload, *, observed_at, collected_at, source_time=None,
                available_at=None, revision=None, status="OK", provenance=None,
                stale_after_seconds=None, collection_mode="MANUAL", pit_eligible=None,
                quality_flags=()):
    """Build and validate one record. `revision` defaults to the payload checksum,
    so a changed payload for the same record_id is a new revision automatically.

    `pit_eligible` defaults to: a verifiable `available_at` exists AND the record
    was collected LIVE or DERIVED from eligible inputs. It can be lowered but a
    BACKFILL record can never be made eligible.
    """
    if not isinstance(source, str) or not source or not isinstance(record_id, str) or not record_id:
        raise RecordError("source and record_id are required strings")
    if status not in STATUSES:
        raise RecordError(f"status must be one of {STATUSES}")
    if collection_mode not in COLLECTION_MODES:
        raise RecordError(f"collection_mode must be one of {COLLECTION_MODES}")
    flags = sorted({str(f) for f in quality_flags})
    if collection_mode == "BACKFILL" and available_at is not None:
        raise RecordError("backfilled records cannot claim a verified available_at")
    default_eligible = available_at is not None and collection_mode != "BACKFILL" \
        and status == "OK"
    if pit_eligible is None:
        pit_eligible = default_eligible
    elif pit_eligible and not default_eligible:
        raise RecordError("pit_eligible requires a verified available_at, non-backfill, OK status")
    if len(_canonical(payload)) > MAX_PAYLOAD_BYTES:
        raise RecordError(f"payload exceeds {MAX_PAYLOAD_BYTES} bytes; normalise it first")
    if provenance is not None and not isinstance(provenance, dict):
        raise RecordError("provenance must be an object")
    observed = _iso(observed_at, "observed_at", True)
    source_t = _iso(source_time, "source_time", False)
    digest = checksum(payload)
    return {
        "source": source, "record_id": record_id, "schema_version": SCHEMA_VERSION,
        "source_time": source_t, "observed_at": observed,
        "available_at": _iso(available_at, "available_at", False),
        "collected_at": _iso(collected_at, "collected_at", True),
        "revision": revision or digest[:16],
        "freshness": freshness(source_t, observed, stale_after_seconds),
        "status": status, "provenance": provenance or {}, "payload_sha256": digest,
        "payload": payload, "collection_mode": collection_mode,
        "pit_eligible": bool(pit_eligible), "quality_flags": flags,
    }


class IntelStore:
    def __init__(self, root: Path, quiet_guard=None):
        self.root = Path(root)
        self.quiet_guard = quiet_guard        # callable(now) -> bool; refuse writes when True
        self._seen: dict[str, set] = {}
        self._latest: dict[tuple, dict] = {}
        self.corrupt_lines = 0

    # ------------------------------------------------------------------ read
    def files(self, source):
        folder = self.root / source
        return sorted(folder.glob("*.jsonl")) if folder.exists() else []

    def read(self, source, day: str | None = None):
        """Valid records in write order. Torn or corrupt lines are skipped; the count
        of those seen by the most recent read is kept in `corrupt_lines`."""
        paths = [self.root / source / f"{day}.jsonl"] if day else self.files(source)
        self.corrupt_lines = 0
        for path in paths:
            if not path.exists():
                continue
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                        if not isinstance(record, dict) or set(record) not in (set(FIELDS), set(V1_FIELDS)):
                            raise ValueError
                    except ValueError:
                        self.corrupt_lines += 1
                        continue
                    yield record

    def _index(self, source):
        if source not in self._seen:
            seen = set()
            for record in self.read(source):
                key = (record["record_id"], record["revision"])
                seen.add(key)
                self._latest[(source, record["record_id"])] = record
            self._seen[source] = seen
        return self._seen[source]

    def latest(self, source, record_id):
        self._index(source)
        return self._latest.get((source, record_id))

    def revisions(self, source, record_id):
        return [r for r in self.read(source) if r["record_id"] == record_id]

    # ----------------------------------------------------------------- write
    def append(self, record, now=None) -> bool:
        """Write one record. Returns False for a duplicate. Never rewrites a line."""
        if set(record) != set(FIELDS):
            raise RecordError("record does not match the schema; use make_record()")
        moment = now or datetime.now(IST)
        if self.quiet_guard is not None and self.quiet_guard(moment):
            raise QuietWindowError("writes are paused during the S3 quiet window")
        seen = self._index(record["source"])
        key = (record["record_id"], record["revision"])
        if key in seen:
            return False
        day = datetime.fromisoformat(record["collected_at"]).astimezone(IST).date().isoformat()
        path = self.root / record["source"] / f"{day}.jsonl"
        line = _canonical(record).decode("utf-8") + "\n"
        last = None
        for delay in (0.0, *RETRY_SECONDS):
            time.sleep(delay)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a+b") as handle:
                    # Fence off a torn last line left by a crash.
                    handle.seek(0, os.SEEK_END)
                    if handle.tell() > 0:
                        handle.seek(-1, os.SEEK_END)
                        if handle.read(1) != b"\n":
                            handle.write(b"\n")
                    handle.write(line.encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
                seen.add(key)
                self._latest[(record["source"], record["record_id"])] = record
                return True
            except OSError as error:
                last = error
        raise OSError(f"intel store write failed: {type(last).__name__}")
