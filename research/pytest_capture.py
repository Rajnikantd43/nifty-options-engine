"""Windows test-runner preflight and persistent full-suite capture.

Use `python -m research.pytest_capture --check-only` before a test run. The full
suite mode refuses to start if another pytest process is already running.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
TH32CS_SNAPPROCESS = 0x00000002


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32), ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32), ("szExeFile", ctypes.c_wchar * 260),
    ]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort),
                ("Buffer", ctypes.c_void_p)]


def _process_command_line(pid: int) -> str | None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ntdll.NtQueryInformationProcess.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, 0, pid)
    if not handle:
        return None
    try:
        buffer = ctypes.create_string_buffer(65_536)
        returned = ctypes.c_uint32()
        status = ntdll.NtQueryInformationProcess(handle, 60, buffer, len(buffer),
                                                  ctypes.byref(returned))
        if status < 0 or returned.value < ctypes.sizeof(UNICODE_STRING):
            return None
        text = ctypes.cast(buffer, ctypes.POINTER(UNICODE_STRING)).contents
        if not text.Buffer or text.Length == 0:
            return ""
        return ctypes.wstring_at(text.Buffer, text.Length // ctypes.sizeof(ctypes.c_wchar))
    finally:
        kernel32.CloseHandle(handle)


def active_pytest_processes() -> list[dict[str, Any]]:
    if os.name != "nt":
        raise RuntimeError("this process preflight currently requires Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if snapshot in (None, invalid_handle):
        raise ctypes.WinError(ctypes.get_last_error())
    processes = []
    try:
        item = PROCESSENTRY32W()
        item.dwSize = ctypes.sizeof(item)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(item))
        while ok:
            image = item.szExeFile.lower()
            if image in {"python.exe", "pythonw.exe", "pytest.exe"}:
                command = _process_command_line(item.th32ProcessID)
                if command is None:
                    raise RuntimeError(
                        f"cannot inspect command line for Python PID {item.th32ProcessID}; "
                        "refusing to start another pytest run")
                normalized = command.lower()
                if ("pytest.exe" in normalized or "-m pytest" in normalized
                        or re.search(r"(?:^|[\\/ ])pytest(?:\s|$)", normalized)):
                    processes.append({"pid": item.th32ProcessID, "image": image})
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(item))
    finally:
        kernel32.CloseHandle(snapshot)
    return processes


def _now() -> datetime:
    return datetime.now(timezone.utc)


def run_full_suite() -> int:
    active = active_pytest_processes()
    if active:
        print(json.dumps({"status": "BLOCKED_ACTIVE_PYTEST", "processes": active}))
        return 2
    started = _now()
    tag = started.strftime("%Y%m%dT%H%M%S_%fZ")
    folder = Path(os.environ.get("TEMP", Path.home())) / "nifty-chart-phase25-tests"
    folder.mkdir(parents=True, exist_ok=True)
    log_path = folder / f"full-suite-{tag}.log"
    metadata_path = folder / f"full-suite-{tag}.json"
    command = [sys.executable, "-m", "pytest", "-q", "--tb=short"]
    with log_path.open("x", encoding="utf-8", newline="\n") as log:
        process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                                   stdout=log, stderr=subprocess.STDOUT,
                                   text=True, shell=False)
        exit_code = process.wait()
    ended = _now()
    text = log_path.read_text(encoding="utf-8", errors="replace")
    summary_lines = [line.strip() for line in text.splitlines()
                     if re.search(r"\b(?:passed|failed|error|errors)\b", line)]
    record = {
        "status": "COMPLETED" if exit_code == 0 else "FAILED",
        "started_at_utc": started.isoformat(),
        "ended_at_utc": ended.isoformat(),
        "duration_seconds": (ended - started).total_seconds(),
        "interpreter": sys.executable,
        "working_directory": str(Path(__file__).resolve().parents[1]),
        "command": command,
        "test_summary_lines": summary_lines[-5:],
        "exit_code": exit_code,
        "log_path": str(log_path),
        "protected_holdout_access": False,
    }
    with metadata_path.open("x", encoding="utf-8", newline="\n") as metadata:
        json.dump(record, metadata, sort_keys=True, indent=2)
        metadata.write("\n")
    print(json.dumps(record, sort_keys=True))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true",
                        help="inspect processes without launching tests")
    args = parser.parse_args(argv)
    active = active_pytest_processes()
    if args.check_only:
        print(json.dumps({"status": "ACTIVE_PYTEST" if active else "NO_ACTIVE_PYTEST",
                          "processes": active}))
        return 2 if active else 0
    if active:
        print(json.dumps({"status": "BLOCKED_ACTIVE_PYTEST", "processes": active}))
        return 2
    return run_full_suite()


if __name__ == "__main__":
    raise SystemExit(main())
