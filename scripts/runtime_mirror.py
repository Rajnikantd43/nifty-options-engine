"""Mirror the local runtime folders back into the project after the session (24 Oct 2026).

When DATA_DIR / LOG_DIR point outside the project (local NTFS, off OneDrive), the
project's data/ and logs/ become a mirror. They are refreshed after the engine
stops, so that
  * readers that hard-code <project>/data/<day> keep working: the frozen DW
    forward test (research/forward_dw.py hashes its own source), daywalk and the
    audit scripts;
  * OneDrive still backs up (and versions) every session file.

Rules:
  * refuses while the engine runs (live RUNNING.lock or runtime_status running);
  * never deletes anything at the destination;
  * day-folder files are append-only: a destination file is replaced only when it
    is a byte prefix of the source (the source grew). Any other difference is a
    CONFLICT: not copied, reported, exit code 2;
  * other files (state JSON, outbox records, rotated logs) are replaced; OneDrive
    keeps the previous version;
  * every copy is written to a temporary name, fsync'd, renamed, then re-hashed;
  * engine control files (locks, STOP, PAUSE_ENTRIES) are never mirrored;
  * research/ is never touched (research lives in the project already).

In-session exception (--prefix-day): the frozen DW forward prediction reads
<project>/data/<today>/decision_inputs.csv and candles_5m.csv at 09:48. For those
two files only, the complete rows written so far (bytes up to the last newline)
are copied while the engine runs. The engine's own files are only read. The
post-session mirror later extends them (the copy is always a prefix).

Usage:  python scripts/runtime_mirror.py [--check | --prefix-day YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
from datetime import datetime, time
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config.runtime_paths import LEGACY_DATA, PROJECT_ROOT, check, mirrored, storage  # noqa: E402

CONTROL = {"RUNNING.lock", "SCHEDULED.lock", "RUNNING.pid", "STOP", "PAUSE_ENTRIES"}
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _is_prefix(short: Path, long: Path) -> bool:
    size = short.stat().st_size
    if size > long.stat().st_size:
        return False
    with open(short, "rb") as a, open(long, "rb") as b:
        while size > 0:
            chunk = a.read(min(1 << 20, size))
            if not chunk or b.read(len(chunk)) != chunk:
                return False
            size -= len(chunk)
    return True


def copy_verified(source: Path, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".mirror-tmp")
    with open(source, "rb") as src, open(temp, "wb") as dst:
        for block in iter(lambda: src.read(1 << 20), b""):
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(temp, target)
    digest = sha(target)
    if digest != sha(source):
        raise OSError(f"hash mismatch after copy: {target}")
    return digest


def engine_running(data: Path) -> bool:
    try:
        status = json.loads((data / "runtime_status.json").read_text(encoding="utf-8"))
        if status.get("running"):
            return True
    except (OSError, ValueError):
        pass
    lock = data / "RUNNING.lock"
    if not lock.exists():
        return False
    # The engine holds an OS lock on RUNNING.lock for its whole run. A free lock
    # means no engine; it is released at once. Never probed in the start window.
    if time(8, 45) <= datetime.now().time() <= time(9, 20):
        return True
    from app.utils.session_lock import SessionLock
    probe = SessionLock(lock)
    if not probe.acquire():
        return True
    probe.release()
    return False


def mirror_tree(source: Path, dest: Path, *, append_only, skip=lambda rel: False, check_only=False):
    report = {"copied": [], "unchanged": 0, "conflicts": [], "errors": []}
    if not source.is_dir():
        return report
    for path in sorted(p for p in source.rglob("*") if p.is_file()):
        rel = path.relative_to(source)
        if skip(rel) or path.name.endswith(".mirror-tmp"):
            continue
        target = dest / rel
        try:
            if target.exists():
                if target.stat().st_size == path.stat().st_size and sha(target) == sha(path):
                    report["unchanged"] += 1
                    continue
                if append_only(rel) and not _is_prefix(target, path):
                    report["conflicts"].append(str(rel))
                    continue
            if not check_only:
                copy_verified(path, target)
            report["copied"].append(str(rel))
        except OSError as error:
            report["errors"].append(f"{rel}: {type(error).__name__}")
    return report


PREFIX_FILES = ("decision_inputs.csv", "candles_5m.csv")


def prefix_copy(day, config=None, names=PREFIX_FILES):
    config = config or storage()
    if not mirrored(config):
        return {"skipped": "not mirrored"}, 0
    if not DAY.fullmatch(day):
        return {"refused": "BAD_DAY"}, 3
    result = {"day": day, "copied": {}, "unchanged": [], "conflicts": [], "missing": []}
    for name in names:
        source = config.data_path() / day / name
        target = LEGACY_DATA / day / name
        try:
            data = source.read_bytes()
        except FileNotFoundError:
            result["missing"].append(name)
            continue
        data = data[:data.rfind(b"\n") + 1]           # complete rows only
        if target.exists():
            old = target.read_bytes()
            if old == data:
                result["unchanged"].append(name)
                continue
            if not data.startswith(old):
                result["conflicts"].append(name)
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".mirror-tmp")
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        if sha(target) != hashlib.sha256(data).hexdigest():
            result["conflicts"].append(name + " (hash mismatch)")
            continue
        result["copied"][name] = len(data)
    return result, (2 if result["conflicts"] else 0)


def run(check_only=False, config=None):
    config = config or storage()
    paths = check(config)
    result = {"at": datetime.now().isoformat(timespec="seconds"), "config": paths, "check_only": check_only}
    if paths["problems"]:
        result["refused"] = "CONFIG_PROBLEMS"
        return result, 3
    if not mirrored(config):
        result["skipped"] = "DATA_DIR is the project data folder; nothing to mirror"
        return result, 0
    data = config.data_path()
    if engine_running(data):
        result["refused"] = "ENGINE_RUNNING"
        return result, 4

    def data_skip(rel):
        return rel.parts[0] in ("research",) or (len(rel.parts) == 1 and rel.name in CONTROL)

    def day_file(rel):
        return bool(DAY.fullmatch(rel.parts[0])) and len(rel.parts) > 1
    result["data"] = mirror_tree(data, LEGACY_DATA, append_only=day_file, skip=data_skip,
                                 check_only=check_only)
    logs = config.log_path()
    legacy_logs = PROJECT_ROOT / "logs"
    if logs.resolve() != legacy_logs.resolve():
        result["logs"] = mirror_tree(logs, legacy_logs, append_only=lambda rel: False,
                                     check_only=check_only)
    parts = [result[k] for k in ("data", "logs") if k in result]
    conflicts = sum(len(p["conflicts"]) for p in parts)
    errors = sum(len(p["errors"]) for p in parts)
    if not check_only:
        folder = data / "mirror_reports"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"mirror-{datetime.now():%Y%m%d-%H%M%S}.json").write_text(
            json.dumps(result, indent=1), encoding="utf-8")
    return result, (2 if conflicts or errors else 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="report what would be copied; write nothing")
    parser.add_argument("--prefix-day", help="in-session: complete rows of the DW forward inputs only")
    args = parser.parse_args(argv)
    if args.prefix_day:
        result, code = prefix_copy(args.prefix_day)
        print(json.dumps(result))
        return code
    result, code = run(args.check)
    summary = {k: v for k, v in result.items() if k not in ("data", "logs")}
    for k in ("data", "logs"):
        if k in result:
            summary[k] = {"copied": len(result[k]["copied"]), "unchanged": result[k]["unchanged"],
                          "conflicts": result[k]["conflicts"][:20], "errors": result[k]["errors"][:20]}
    print(json.dumps(summary, indent=1))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
