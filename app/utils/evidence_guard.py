"""Fail-closed write primitives for protected research evidence.

Codex audit CM10 (2026-10-20): the scheduled history refresh replaced whole month files
in place, including exposed dates. Everything that publishes evidence goes through
these helpers instead:

* write_once      -- exclusive creation of a complete file. A crash leaves only a
                     temporary file (never a torn final file); an existing file with
                     different bytes is a COLLISION and is never replaced.
* append_line     -- one fsync'd JSON line appended to a journal (never a rewrite).
* is_append_only  -- True when `new` keeps every row of `old` unchanged, in order,
                     and only adds rows after them.
* sha256_file     -- content digest used to bind outcomes and manifests.

These guard against this repository's own jobs. They are not an access-control system:
a person with file access can still read or change files.
"""

import hashlib
import json
import os
import uuid
from pathlib import Path


class EvidenceCollision(RuntimeError):
    """A protected path already holds different bytes. Nothing was written."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def write_once(path, data: bytes) -> bool:
    """Create `path` with exactly `data`. Returns True if created, False if an identical
    file already existed. Raises EvidenceCollision if different bytes are there."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with open(temporary, "xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        try:
            os.link(temporary, path)            # atomic and exclusive (NTFS and POSIX)
        except FileExistsError:
            raise
        except OSError:
            os.rename(temporary, path)          # no hard links: Windows rename is still exclusive
            return True
    except FileExistsError:
        if path.read_bytes() == data:
            return False
        raise EvidenceCollision(f"{path.name}: existing content differs; not replaced")
    finally:
        temporary.unlink(missing_ok=True)
    return True


def append_line(path, record) -> None:
    """Append one JSON line with a single write and fsync."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, allow_nan=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0))
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def read_jsonl(path):
    """(records, bad_line_count). Unparseable (e.g. torn) lines are counted, never removed."""
    path = Path(path)
    if not path.exists():
        return [], 0
    out, bad = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(value, dict):
            out.append(value)
        else:
            bad += 1
    return out, bad


def is_append_only(old_rows, new_rows) -> bool:
    """`new_rows` starts with exactly `old_rows` and adds only later rows (by first column)."""
    old_rows, new_rows = list(old_rows), list(new_rows)
    if len(new_rows) < len(old_rows) or new_rows[:len(old_rows)] != old_rows:
        return False
    if old_rows and any(row[0] <= old_rows[-1][0] for row in new_rows[len(old_rows):]):
        return False
    return True
