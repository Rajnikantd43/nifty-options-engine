"""Risk-worker gap diagnostics (24 Oct 2026). Diagnostics only: never gates entries.

On 23 Oct the risk worker went 3.67 s without a completed check at 10:20:12 while
flat, and nothing recorded why. This probe keeps just enough evidence to tell the
candidate causes apart:

* lock contention: the worker kept looping but could not take the position lock
  (LiveSafety counts its iterations and lock refusals);
* process-wide starvation (GIL held by C code, paging, a frozen process): this
  probe's own sampler wakes up late too;
* garbage collection: gc.callbacks pauses overlapping the gap;
* memory pressure: working set, page faults and free physical memory (Windows).

When the worker has been stale for STALE_SECONDS, the sampler writes every
thread's stack once per episode to logs/riskgap-<time>.log.
"""
from collections import deque
import ctypes
import faulthandler
import gc
import json
import logging
import sys
import threading
import time

LOGGER = logging.getLogger(__name__)
STALE_SECONDS = 1.5
PERIOD = .25
LATE_SECONDS = .1           # sampler wake-ups later than this are recorded
GC_SECONDS = .05            # collections longer than this are recorded


def memory():
    """Process working set / page faults and free physical memory. {} off Windows.

    27 Oct: the process figures always read 0. The pseudo-handle from
    GetCurrentProcess() (-1) went through ctypes' default int conversion, so the
    64-bit HANDLE argument was malformed and GetProcessMemoryInfo failed silently.
    Private WinDLL instances with explicit HANDLE types (no change to the shared
    ctypes.windll function objects); a failed call now omits the process fields
    instead of reporting zeros."""
    if sys.platform != "win32":
        return {}
    try:
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        class Status(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        kernel32, psapi = _windows_api()
        out = {}
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            out.update(working_set_mb=round(counters.WorkingSetSize / 2**20, 1),
                       page_faults=counters.PageFaultCount)
        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            out.update(available_mb=round(status.ullAvailPhys / 2**20), memory_load_percent=status.dwMemoryLoad)
        return out
    except Exception:
        return {}


_API = []


def _windows_api():
    """kernel32/psapi with explicit HANDLE signatures (private instances, built once)."""
    if not _API:
        from ctypes import wintypes
        kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.c_void_p]
        kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                        ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        psapi.EnumProcesses.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        psapi.EnumProcesses.restype = wintypes.BOOL
        _API.extend((kernel32, psapi))
    return _API[0], _API[1]


def top_processes(limit=5):
    """The largest applications by committed private memory, grouped by executable
    name: [(name, process_count, private_mb)], largest first. Names only (no command
    lines, paths or users). [] off Windows or on any failure; never raises.
    27 Oct: lets the watcher say which applications are exhausting RAM."""
    if sys.platform != "win32":
        return []
    try:
        from ctypes import wintypes

        class CountersEx(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage",
                    "PeakPagefileUsage", "PrivateUsage")]

        kernel32, psapi = _windows_api()
        ids = (wintypes.DWORD * 4096)()
        used = wintypes.DWORD()
        if not psapi.EnumProcesses(ids, ctypes.sizeof(ids), ctypes.byref(used)):
            return []
        totals = {}
        for pid in ids[:used.value // ctypes.sizeof(wintypes.DWORD)]:
            handle = kernel32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                continue                                          # system / protected process
            try:
                buffer, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
                counters = CountersEx()
                counters.cb = ctypes.sizeof(CountersEx)
                if not (kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
                        and psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)):
                    continue
                name = buffer.value.rsplit("\\", 1)[-1]
                name = name[:-4] if name.lower().endswith(".exe") else name
                count, total = totals.get(name, (0, 0))
                totals[name] = (count + 1, total + counters.PrivateUsage)
            finally:
                kernel32.CloseHandle(handle)
        ranked = sorted(totals.items(), key=lambda item: -item[1][1])[:limit]
        return [(name, count, round(total / 2**20)) for name, (count, total) in ranked]
    except Exception:
        return []


class GapProbe:
    def __init__(self, folder, stale, context=lambda: {}):
        """`stale()` -> seconds since the risk worker's last completed check (or None);
        `context()` -> extra fields for a dump (lock holder, loop counters)."""
        self.folder, self.stale, self.context = folder, stale, context
        self.late = deque(maxlen=200)       # (monotonic, seconds late)
        self.pauses = deque(maxlen=200)     # (monotonic end, generation, seconds)
        self.dumps = []
        self._gc_started = None
        self._stop = threading.Event()
        gc.callbacks.append(self._gc)
        self.thread = threading.Thread(target=self._run, name="gap-probe", daemon=True)
        self.thread.start()

    def _gc(self, phase, info):
        if phase == "start":
            self._gc_started = time.perf_counter()
        elif self._gc_started is not None:
            seconds = time.perf_counter() - self._gc_started
            if seconds > GC_SECONDS:
                self.pauses.append((time.monotonic(), info.get("generation"), round(seconds, 3)))

    @staticmethod
    def _snapshot(items, attempts=5):
        """A copy of a deque that other threads append to. 26 Oct 09:23: iterating it
        while the sampler thread (or a GC callback, which runs in whatever thread
        triggered the collection, the risk worker included) appended raised
        "deque mutated during iteration" and killed the risk worker. No lock is used:
        a GC callback re-entering on the same thread would deadlock on one."""
        for _ in range(attempts):
            try:
                return list(items)
            except RuntimeError:
                continue
        raise RuntimeError("deque kept changing while being copied")

    def window(self, start, end):
        """Evidence overlapping [start, end] (monotonic). Never raises (26 Oct):
        diagnostics must not stop the safety thread that asks for them."""
        try:
            late = [s for t, s in self._snapshot(self.late) if start <= t <= end + PERIOD]
            pauses = [{"generation": g, "seconds": s} for t, g, s in self._snapshot(self.pauses)
                      if start <= t <= end + .05]
        except Exception as error:
            return {"probe_error": type(error).__name__, "memory": memory()}
        return {"sampler_late_max_seconds": round(max(late), 3) if late else 0.0,
                "sampler_late_count": len(late), "gc_pauses": pauses,
                "gc_pause_seconds": round(sum(p["seconds"] for p in pauses), 3), "memory": memory()}

    def _run(self):
        dumped = False
        expected = time.monotonic() + PERIOD
        while not self._stop.wait(max(0.0, expected - time.monotonic())):
            now = time.monotonic()
            if now - expected > LATE_SECONDS:
                self.late.append((now, now - expected))
            expected = now + PERIOD
            try:
                age = self.stale()
            except Exception:
                age = None
            if age is None or age < STALE_SECONDS:
                dumped = False
                continue
            if not dumped:
                dumped = True
                self._dump(age)

    def _dump(self, age):
        try:
            from app.utils.time_utils import now_ist
            self.folder.mkdir(parents=True, exist_ok=True)
            path = self.folder / f"riskgap-{now_ist():%Y%m%d-%H%M%S}.log"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(f"Risk worker without a completed check for {age:.2f}s at {now_ist().isoformat()}\n")
                faulthandler.dump_traceback(file=handle, all_threads=True)
                now = time.monotonic()
                detail = {**self.window(now - age, now), **self.context()}
                handle.write(json.dumps(detail, default=str) + "\n")
            self.dumps = (self.dumps + [path.name])[-20:]
            LOGGER.warning("Risk worker stale %.2fs; diagnostics written to %s", age, path.name)
        except Exception:
            LOGGER.exception("Could not write risk-gap diagnostics")

    def close(self):
        self._stop.set()
        try:
            gc.callbacks.remove(self._gc)
        except ValueError:
            pass
        self.thread.join(1)
