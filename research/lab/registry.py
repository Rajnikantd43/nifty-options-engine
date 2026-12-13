"""Append-only CSV experiment registry and immutable JSON artifacts."""

import csv
import json
import os
from pathlib import Path
import tempfile

from research.lab.contracts import ExperimentRecord

FIELDNAMES = tuple(ExperimentRecord.__dataclass_fields__)


class RegistryError(RuntimeError):
    pass


def append_record(path: Path, record: ExperimentRecord) -> bool:
    """Atomically append one unique experiment; duplicate IDs are refused.

    Returns False for an exact idempotent replay. A changed replay with the same
    ID raises, preserving the original evidence. This registry is single-writer.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    if path.exists():
        with path.open("r", newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != FIELDNAMES:
                raise RegistryError("registry schema mismatch; refusing to rewrite")
            rows = list(reader)
    row = record.to_csv_row()
    old = next((item for item in rows if item.get("experiment_id") == record.experiment_id), None)
    if old is not None:
        if old == row:
            return False
        raise RegistryError(f"experiment_id already exists with different evidence: {record.experiment_id}")

    fd, temporary_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDNAMES, extrasaction="raise")
            writer.writeheader()
            writer.writerows(rows)
            writer.writerow(row)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def write_immutable_json(directory: Path, name: str, document: dict) -> Path:
    """Atomically create an artifact; an existing path is never overwritten."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    if target.exists():
        try:
            if json.loads(target.read_text(encoding="utf-8")) == document:
                return target
        except (OSError, ValueError):
            pass
        raise RegistryError(f"artifact already exists with different content: {target}")
    fd, temporary_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=directory)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            raise RegistryError(f"artifact already exists: {target}") from None
    finally:
        temporary.unlink(missing_ok=True)
    return target


def read_records(path: Path) -> list[dict[str, str]]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != FIELDNAMES:
            raise RegistryError("registry schema mismatch")
        return list(reader)
