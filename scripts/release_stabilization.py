"""Staged, reversible, byte-verified release of the engine stabilization candidate.

Paper only. Never places orders, never starts, stops or restarts any process,
never edits .env, schedules or tasks, never pushes. Prints only non-secret
configuration keys.

    python scripts/release_stabilization.py preflight --release <release dir> [--live <live tree>]
    python scripts/release_stabilization.py deploy    --release <release dir> --confirm
    python scripts/release_stabilization.py verify    --release <release dir>
    python scripts/release_stabilization.py rollback  --checkpoint <checkpoint dir> --confirm

<release dir> holds manifest.json and files/<relative path> (an immutable copy
of the candidate). `deploy` refuses unless every preflight check passes; it
first checkpoints the live files it will replace (with hashes), copies bytes,
then re-hashes every file and rolls itself back on any mismatch.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

LIVE = Path(__file__).resolve().parents[1]
CHECKPOINTS = Path(r"C:\NiftyData\source_checkpoints")
SAFE_KEYS = ("ENABLE_LIVE_TRADING", "AI_REQUIRED", "REQUIRE_REMOTE_ALERTS", "PAPER_ENTRY_POLICY",
             "MAX_TRADES_PER_DAY", "AI_TIMEOUT_SECONDS", "ALERT_CHANNEL")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def sha(path):
    path = Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _env_values():
    values = {}
    try:
        for line in (LIVE / ".env").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() in SAFE_KEYS:
                values[key.strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return values


def _pid_alive(pid):
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259                                             # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def preflight(release, now=None):
    now = now or dt.datetime.now(IST)
    manifest = json.loads((Path(release) / "manifest.json").read_text(encoding="utf-8"))
    data = LIVE / "data"
    checks = []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    clock = now.time()
    check("outside market hours (not 08:30-16:00 IST on a weekday)",
          now.weekday() >= 5 or not (dt.time(8, 30) <= clock <= dt.time(16, 0)), now.isoformat())
    pid_file = data / "RUNNING.pid"
    pid = None
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").split()[0])
        except (OSError, ValueError, IndexError):
            pid = None
    check("paper engine not running", pid is None or not _pid_alive(pid), f"RUNNING.pid={pid}")

    day = now.date().isoformat()
    state_file = data / day / "position_state.csv"
    open_positions = []
    if state_file.exists():
        import csv
        csv.field_size_limit(10 ** 9)
        latest = {}
        with open(state_file, newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                latest[row["position_id"]] = json.loads(row["state_json"])["position"]["is_open"]
        open_positions = [pid_ for pid_, is_open in latest.items() if is_open]
    check("no OPEN paper position in today's journal", not open_positions, ", ".join(open_positions))

    outbox = data / "alert_outbox"
    pending = []
    for path in outbox.glob("*.json") if outbox.exists() else []:
        try:
            state = json.loads(path.read_text()).get("state")
        except (OSError, ValueError):
            state = "UNREADABLE"
        if state not in ("DELIVERED", "EXPIRED", "WITHDRAWN", "ACKNOWLEDGED"):
            pending.append(f"{path.stem}:{state}")
    check("alert outbox has no unfinished records", not pending, ", ".join(pending[:10]))

    marker = data / "safety_session.json"
    try:
        marker_state = json.loads(marker.read_text()).get("state") if marker.exists() else "ABSENT"
    except (OSError, ValueError):
        marker_state = "UNREADABLE"
    check("safety marker readable", marker_state != "UNREADABLE", marker_state)

    env = _env_values()
    check("live trading disabled", env.get("ENABLE_LIVE_TRADING", "False").lower() == "false",
          env.get("ENABLE_LIVE_TRADING", "unset"))
    check("AI_REQUIRED enabled", env.get("AI_REQUIRED", "").lower() == "true", env.get("AI_REQUIRED", "unset"))
    check("PAPER_ENTRY_POLICY recognised", env.get("PAPER_ENTRY_POLICY", "strict").lower() in ("strict", "recoverable"),
          env.get("PAPER_ENTRY_POLICY", "unset (strict)"))

    files = manifest["files"]
    bad_source = [p for p, row in files.items() if sha(Path(release) / "files" / p) != row["sha256"]]
    check("release copy matches its manifest", not bad_source, ", ".join(bad_source))
    drift = [p for p, row in files.items() if sha(LIVE / p) not in (row["live_before"], row["sha256"])]
    check("live files unchanged since the manifest was cut (or already this release)", not drift, ", ".join(drift))

    vx1 = json.loads((data / "research" / "vx1_forward" / "manifest.json").read_text())
    vx1_bad = [p for p, h in vx1["body"]["dependencies"].items() if sha(LIVE / p) != h]
    check("eight frozen VX1 dependencies match", not vx1_bad and len(vx1["body"]["dependencies"]) == 8,
          ", ".join(vx1_bad))
    touches_frozen = [p for p in files if p in vx1["body"]["dependencies"]]
    check("release does not touch frozen VX1 files", not touches_frozen, ", ".join(touches_frozen))
    return {"release": manifest["version"], "at": now.isoformat(), "ok": all(c["ok"] for c in checks),
            "checks": checks, "config": env, "marker": marker_state}


def deploy(release, confirm):
    report = preflight(release)
    if not report["ok"] or not confirm:
        report["deployed"] = False
        report["reason"] = "preflight failed" if not report["ok"] else "--confirm not given"
        return report
    manifest = json.loads((Path(release) / "manifest.json").read_text(encoding="utf-8"))
    stamp = dt.datetime.now(IST).strftime("%Y%m%dT%H%M%S")
    checkpoint = CHECKPOINTS / f"pre-{manifest['version']}-{stamp}"
    (checkpoint / "files").mkdir(parents=True)
    saved = {}
    for rel in manifest["files"]:
        source = LIVE / rel
        if source.exists():
            target = checkpoint / "files" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        saved[rel] = sha(source)
    (checkpoint / "checkpoint.json").write_text(json.dumps({"release": manifest["version"], "files": saved}, indent=1))
    bad = [rel for rel, h in saved.items() if h is not None and sha(checkpoint / "files" / rel) != h]
    if bad:
        return {"deployed": False, "reason": "checkpoint copy mismatch", "files": bad}
    for rel in manifest["files"]:
        target = LIVE / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(release) / "files" / rel, target)
    wrong = [rel for rel, row in manifest["files"].items() if sha(LIVE / rel) != row["sha256"]]
    if wrong:
        rollback(checkpoint, True)
        return {"deployed": False, "reason": "post-copy hash mismatch; rolled back", "files": wrong}
    record = {"deployed": True, "release": manifest["version"], "checkpoint": str(checkpoint),
              "at": dt.datetime.now(IST).isoformat(), "files": len(manifest["files"])}
    (checkpoint / "deployed.json").write_text(json.dumps(record, indent=1))
    return record


def verify(release):
    manifest = json.loads((Path(release) / "manifest.json").read_text(encoding="utf-8"))
    rows = {rel: ("RELEASE" if sha(LIVE / rel) == row["sha256"] else
                  "PRE_RELEASE" if sha(LIVE / rel) == row["live_before"] else "UNKNOWN")
            for rel, row in manifest["files"].items()}
    return {"release": manifest["version"], "states": rows,
            "all_release": all(v == "RELEASE" for v in rows.values())}


def rollback(checkpoint, confirm):
    checkpoint = Path(checkpoint)
    record = json.loads((checkpoint / "checkpoint.json").read_text())
    if not confirm:
        return {"rolled_back": False, "reason": "--confirm not given"}
    for rel, digest in record["files"].items():
        target = LIVE / rel
        if digest is None:
            if target.exists():
                target.unlink()                     # file did not exist before the release
            continue
        shutil.copyfile(checkpoint / "files" / rel, target)
    wrong = [rel for rel, digest in record["files"].items() if sha(LIVE / rel) != digest]
    return {"rolled_back": not wrong, "mismatched": wrong, "checkpoint": str(checkpoint)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("preflight", "deploy", "verify", "rollback"))
    parser.add_argument("--release")
    parser.add_argument("--checkpoint")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--live", help="live application folder (default: this script's tree)")
    args = parser.parse_args(argv)
    if args.live:
        global LIVE
        LIVE = Path(args.live)
    if args.action == "preflight":
        result = preflight(args.release)
    elif args.action == "deploy":
        result = deploy(args.release, args.confirm)
    elif args.action == "verify":
        result = verify(args.release)
    else:
        result = rollback(args.checkpoint, args.confirm)
    print(json.dumps(result, indent=1))
    ok = result.get("ok", result.get("deployed", result.get("all_release", result.get("rolled_back"))))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
