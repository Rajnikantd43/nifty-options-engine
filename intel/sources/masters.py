"""Upstox public instrument masters, downloaded at most once per poll.

The masters are public files (no credentials). They are the only basis for
instrument discovery: MCX contract selection, global-index identity checks and
news-company mapping all read the stored copy, never a hard-coded key.

Each poll downloads ONE segment (rotating), writes it atomically to
`<data_dir>/_masters/<segment>.json.gz` with a sidecar `<segment>.meta.json`,
and emits a metadata record (sha256, row count). Readers must check the age.
"""

import gzip
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from intel.store import make_record

NAME = "instrument_masters"
DEFAULT_SEGMENTS = ("global", "MCX", "NSE")
MAX_MASTER_AGE_HOURS = 36


class MasterUnavailable(RuntimeError):
    pass


def master_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "_masters"


def load_master(data_dir: Path, segment: str, now: datetime,
                max_age_hours: float = MAX_MASTER_AGE_HOURS):
    """(rows, info). Raises MasterUnavailable if absent; flags (does not hide) staleness."""
    folder = master_dir(data_dir)
    path, meta_path = folder / f"{segment}.json.gz", folder / f"{segment}.meta.json"
    if not path.exists() or not meta_path.exists():
        raise MasterUnavailable(f"MASTER_MISSING_{segment}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != meta.get("sha256"):
        raise MasterUnavailable(f"MASTER_CHECKSUM_MISMATCH_{segment}")
    rows = json.loads(gzip.decompress(body))
    fetched = datetime.fromisoformat(meta["fetched_at"])
    age_hours = (now - fetched).total_seconds() / 3600
    return rows, {"segment": segment, "fetched_at": meta["fetched_at"], "sha256": meta["sha256"],
                  "age_hours": round(age_hours, 2), "stale": age_hours > max_age_hours}


def save_master(data_dir: Path, segment: str, body: bytes, fetched_at: datetime, rows: list):
    folder = master_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(body).hexdigest()
    for name, content in ((f"{segment}.json.gz", body),
                          (f"{segment}.meta.json", json.dumps(
                              {"segment": segment, "fetched_at": fetched_at.isoformat(),
                               "sha256": digest, "rows": len(rows)}).encode("utf-8"))):
        temporary = folder / (name + ".tmp")
        temporary.write_bytes(content)
        os.replace(temporary, folder / name)
    return digest


class InstrumentMasterSource:
    name = NAME
    network = True

    def __init__(self, client, data_dir: Path, segments=DEFAULT_SEGMENTS):
        self.client = client
        self.gate = client.gate
        self.data_dir = Path(data_dir)
        self.segments = tuple(segments)
        self._next = 0

    def _oldest_segment(self):
        """The segment whose stored copy is missing or oldest. An in-memory rotation
        restarted at 'global' on every collector restart, so MCX/NSE never refreshed
        (2026-10-12: three restarts, MCX master went stale)."""
        def fetched(segment):
            meta = master_dir(self.data_dir) / f"{segment}.meta.json"
            try:
                return json.loads(meta.read_text(encoding="utf-8"))["fetched_at"]
            except (OSError, ValueError, KeyError):
                return ""                      # missing sorts first
        return min(self.segments, key=fetched)

    def poll(self, now: datetime) -> list[dict]:
        segment = self._oldest_segment()
        body, rows = self.client.instrument_master(segment)
        digest = save_master(self.data_dir, segment, body, now, rows)
        counts = {}
        for row in rows:
            if isinstance(row, dict):
                counts[row.get("segment") or "?"] = counts.get(row.get("segment") or "?", 0) + 1
        return [make_record(
            NAME, f"{segment}|{digest[:16]}", {"segment": segment, "sha256": digest,
                                              "rows": len(rows), "by_segment": counts},
            observed_at=now, collected_at=now, available_at=now, collection_mode="LIVE",
            provenance={"method": "download", "provider": "upstox_public_assets",
                        "file": f"_masters/{segment}.json.gz"})]
