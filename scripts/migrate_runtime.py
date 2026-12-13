"""Prepare the local runtime folder (24 Oct 2026). The owner runs it; nothing is automatic.

    plan    read-only: what would be copied, sizes, free space, configuration checks
    copy    copy <project>/data (except research/) and <project>/logs to --target,
            verify every file by SHA-256, write <target>/migration-manifest.json
    verify  re-hash the target against the manifest

It never edits .env, never deletes or moves the source, and refuses on weekdays
08:30-16:00 and while the engine runs. After `copy` and `verify`, the owner sets
three .env lines (printed by `copy`) and the next start uses the local folder.
Rollback: run scripts/runtime_mirror.py, then restore DATA_DIR=data and
LOG_DIR=logs (and remove RESEARCH_DIR). See docs/STORAGE_RELIABILITY_REMEDIATION.md.
"""
from __future__ import annotations

import argparse
from datetime import datetime, time
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config.runtime_paths import LEGACY_DATA, PROJECT_ROOT, check, storage  # noqa: E402
from scripts.runtime_mirror import CONTROL, copy_verified, engine_running, sha  # noqa: E402

LEGACY_LOGS = PROJECT_ROOT / "logs"


def _files(source: Path, skip):
    return [p for p in sorted(source.rglob("*")) if p.is_file() and not skip(p.relative_to(source))]


def _data_skip(rel):
    return rel.parts[0] == "research" or (len(rel.parts) == 1 and rel.name in CONTROL)


def _blocked(now=None):
    now = now or datetime.now()
    if now.weekday() < 5 and time(8, 30) <= now.time() <= time(16, 0):
        return "MARKET_HOURS"
    if engine_running(LEGACY_DATA):
        return "ENGINE_RUNNING"
    return ""


def plan(target: Path):
    data = _files(LEGACY_DATA, _data_skip)
    logs = _files(LEGACY_LOGS, lambda rel: False) if LEGACY_LOGS.is_dir() else []
    size = sum(p.stat().st_size for p in data + logs)
    anchor = target if target.exists() else target.anchor
    free = shutil.disk_usage(anchor).free
    proposed = storage(environ={"DATA_DIR": str(target / "data"), "LOG_DIR": str(target / "logs"),
                                "RESEARCH_DIR": "data/research"})
    return {"source_data": str(LEGACY_DATA), "source_logs": str(LEGACY_LOGS), "target": str(target),
            "data_files": len(data), "log_files": len(logs), "bytes": size, "free_bytes": free,
            "fits": free > 2 * size, "blocked": _blocked(), "proposed_config": check(proposed),
            "excluded": ["data/research (stays in the project: frozen VX1 path)", *sorted(CONTROL)],
            "env_lines": env_lines(target)}


def env_lines(target: Path):
    return [f"DATA_DIR={target / 'data'}", f"LOG_DIR={target / 'logs'}", "RESEARCH_DIR=data/research"]


def copy(target: Path):
    blocked = _blocked()
    if blocked:
        return {"refused": blocked}, 4
    if (target / "migration-manifest.json").exists():
        return {"refused": "TARGET_ALREADY_MIGRATED", "hint": "use verify, or choose a new --target"}, 5
    manifest = {"created_at": datetime.now().isoformat(timespec="seconds"), "files": {}}
    for source, dest, skip in ((LEGACY_DATA, target / "data", _data_skip),
                               (LEGACY_LOGS, target / "logs", lambda rel: False)):
        for path in _files(source, skip):
            rel = path.relative_to(source)
            out = dest / rel
            if out.exists():
                return {"refused": "TARGET_NOT_EMPTY", "file": str(out)}, 5
            manifest["files"][str(out.relative_to(target))] = {"source": str(path), "sha256": copy_verified(path, out)}
    (target / "migration-manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return {"copied": len(manifest["files"]), "manifest": str(target / "migration-manifest.json"),
            "env_lines": env_lines(target)}, 0


def verify(target: Path):
    manifest = json.loads((target / "migration-manifest.json").read_text(encoding="utf-8"))
    bad, source_changed = [], []
    for rel, item in manifest["files"].items():
        path = target / rel
        if not path.is_file() or sha(path) != item["sha256"]:
            bad.append(rel)
        source = Path(item["source"])
        if source.is_file() and sha(source) != item["sha256"]:
            source_changed.append(rel)
    return {"files": len(manifest["files"]), "target_mismatch": bad[:50],
            "source_changed_since_copy": source_changed[:50]}, (2 if bad else 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("action", choices=("plan", "copy", "verify"))
    parser.add_argument("--target", type=Path, default=Path(r"C:\NiftyData\runtime"))
    parser.add_argument("--confirm", action="store_true", help="required for copy")
    args = parser.parse_args(argv)
    if args.action == "plan":
        result, code = plan(args.target), 0
    elif args.action == "copy":
        result, code = (copy(args.target) if args.confirm else ({"refused": "NEEDS_--confirm"}, 6))
    else:
        result, code = verify(args.target)
    print(json.dumps(result, indent=1))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
