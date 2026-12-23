"""Persistent pre-open gate (rc-.42). Run by the Windows task Nifty50-PreOpen-Gate; read-only.

Checks, all of which must pass for a PASS artifact:
  release          the newest deployed release (C:\\NiftyData\\source_checkpoints\\*\\deployed.json) is
                   byte-identical in the live tree (a rollback or a hand edit fails it)
  repricing_off    LIVE_ENTRY_REPRICE_ENABLED is effectively false
  auth             the Upstox token answers a profile read
  broker_flat      no non-zero position and no working order in the account (engine or manual)
  order_route      the order proxy is reachable, a static IP is registered, the order book reads
  funds            available funds are readable and cover one lot of the ATM option at the ask x
                   (1 + LIVE_ENTRY_MAX_SLIPPAGE_PERCENT) plus buy charges; that cost also fits
                   LIVE_CAPITAL_ALLOCATION
  reconciliation   today's live record has no open/pending trade and no halt; the data folder is
                   writable
It writes data/<day>/preopen_gate.json atomically and signed (app/live/preopen.py). A FAIL artifact
is written too, so the reason is visible; the engine accepts only a PASS. It never sends an order
and never touches LIVE_STOP (its presence is only recorded). Balances and tokens are never printed.

rc-.44: the task runs at 08:50 and retries every 15 minutes until 10:20 (install_preopen_gate_task.ps1).
Runs are serialised by a per-day OS lock (exit 2 = another run held it, nothing written), and a valid
PASS is re-checked immediately before writing, so a later run never replaces it. FAIL alerts are sent
by the early-alerts watcher (app/reports/early_alerts.py preopen_gate_check), not by this script.
"""
from __future__ import annotations

import json
import math
import re
import socket
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config.settings import PROJECT_ROOT, Settings, load_settings  # noqa: E402
from app.live import preopen  # noqa: E402
from app.positions.charges import BUY, order_charges  # noqa: E402
from app.utils.time_utils import now_ist  # noqa: E402

CHECKPOINTS = Path(r"C:\NiftyData\source_checkpoints")
RELEASES = Path(r"C:\NiftyData\releases")
UNDERLYING = "NSE_INDEX|Nifty 50"
TERMINAL = ("complete", "rejected", "cancelled")


class MarketReads:
    """Read-only Upstox market-data client calls (direct, no order proxy)."""

    def __init__(self, settings: Settings):
        from app.broker.upstox import UpstoxClient
        self.client = UpstoxClient(settings)

    def _get(self, path):
        payload = self.client._request("GET", path, headers=self.client._auth_headers(), timeout=(5, 10))
        return self.client._payload_data(payload, expect_list=True)

    def check(self):
        self.client.check_connection()

    def positions(self):
        return self._get("/portfolio/short-term-positions")

    def orders(self):
        return self._get("/order/retrieve-all")

    def contracts(self):
        return self.client.option_contracts(UNDERLYING)

    def chain(self, expiry):
        return self.client.option_chain(UNDERLYING, expiry)


# Codex round 9: only a status explicitly labelled as such ("HTTP 401", "status 503", "status_code=429"),
# never any three-digit number from the message body; and only well-formed Upstox error codes.
_HTTP_STATUS = re.compile(r"\b(?:HTTP|status(?:[ _]code)?)\s*[:=]?\s*([1-5]\d\d)(?![\w.])", re.IGNORECASE)
_BROKER_CODE = re.compile(r"\b(UDAPI\d{6})\b")


def safe_error(error: BaseException) -> str:
    """rc-.44 (Codex 18 Nov): broker exceptions can carry upstream response text, which could echo
    request data. Artifacts and logs keep only the exception type, the HTTP status and Upstox error
    codes (e.g. 'BrokerError (HTTP 401; UDAPI100050)'), never the message text."""
    text = str(error)
    codes = list(dict.fromkeys([f"HTTP {m}" for m in _HTTP_STATUS.findall(text)][:1]
                               + _BROKER_CODE.findall(text)[:3]))
    return type(error).__name__ + (f" ({'; '.join(codes)})" if codes else "")


def _check(fn):
    try:
        ok, detail = fn()
        return {"ok": bool(ok), "detail": detail}
    except Exception as error:                       # any failure to determine = FAIL
        return {"ok": False, "detail": safe_error(error)}


def latest_release(checkpoints: Path):
    records = []
    for path in checkpoints.glob("*/deployed.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("deployed") and record.get("release") and record.get("at"):
            records.append(record)
    return max(records, key=lambda r: r["at"]) if records else None


def release_check(root: Path, checkpoints: Path, releases: Path):
    import hashlib
    record = latest_release(checkpoints)
    if record is None:
        return False, "no deployed release record"
    manifest = json.loads((releases / record["release"] / "manifest.json").read_text(encoding="utf-8"))
    bad = [rel for rel, meta in manifest["files"].items()
           if not (root / rel).exists() or hashlib.sha256((root / rel).read_bytes()).hexdigest() != meta["sha256"]]
    if bad:
        return False, f"{record['release']}: live differs in {', '.join(bad)}"
    return True, record["release"]


def one_lot_cost(settings: Settings, market, today: str):
    expiries = sorted({str(c.get("expiry")) for c in market.contracts()
                       if c.get("expiry") and str(c.get("expiry")) >= today})
    if not expiries:
        raise ValueError("no option expiry")
    contracts = [c for c in market.contracts() if str(c.get("expiry")) == expiries[0]]
    lots = {int(float(c.get("lot_size") or 0)) for c in contracts} - {0}
    if len(lots) != 1:
        raise ValueError(f"ambiguous lot size {sorted(lots)}")
    lot = lots.pop()
    chain = market.chain(expiries[0])
    spot = next(float(r["underlying_spot_price"]) for r in chain if r.get("underlying_spot_price"))
    step = settings.instruments.strike_step
    atm = math.floor(spot / step + 0.5) * step
    row = next(r for r in chain if float(r.get("strike_price")) == atm)
    asks = []
    for side in ("call_options", "put_options"):
        md = (row.get(side) or {}).get("market_data") or {}
        price = float(md.get("ask_price") or 0) or float(md.get("ltp") or 0)
        if price > 0:
            asks.append(price)
    if not asks:
        raise ValueError("no ATM premium")
    limit = max(asks) * (1 + settings.live.entry_max_slippage_percent / 100)
    return lot, round(limit * lot + order_charges(limit, lot, BUY, settings), 2), expiries[0], atm


def proxy_reachable(url: str) -> bool:
    if not url:
        return True                                  # no proxy configured: direct route
    parts = urlsplit(url)
    with socket.create_connection((parts.hostname, parts.port or 80), timeout=3):
        return True


def run_checks(settings: Settings, *, market, orders, now: datetime, root: Path, data_dir: Path,
               checkpoints: Path = CHECKPOINTS, releases: Path = RELEASES, proxy=proxy_reachable) -> dict:
    day = now.date().isoformat()
    checks = {}
    checks["release"] = _check(lambda: release_check(root, checkpoints, releases))
    checks["repricing_off"] = _check(lambda: (not settings.live.entry_reprice_enabled,
                                              f"LIVE_ENTRY_REPRICE_ENABLED={settings.live.entry_reprice_enabled}"))

    def auth():
        market.check()
        return True, "profile read ok"
    checks["auth"] = _check(auth)

    def flat():
        held = [r.get("instrument_token") for r in market.positions()
                if isinstance(r, dict) and int(float(r.get("quantity") or 0)) != 0]
        working = [r.get("tag") or r.get("order_id") for r in market.orders()
                   if isinstance(r, dict) and str(r.get("status") or "").lower() not in TERMINAL]
        return (not held and not working), f"non-zero positions {len(held)}, working orders {len(working)}"
    checks["broker_flat"] = _check(flat)

    def route():
        reachable = proxy(settings.live.order_proxy_url)
        ips = orders.registered_ips()
        book = orders.order_book()
        return (reachable and ips and isinstance(book, list)), \
            f"proxy {'up' if reachable else 'DOWN'}, static IP {'registered' if ips else 'MISSING'}, order book read"
    checks["order_route"] = _check(route)

    def funds():
        lot, cost, expiry, atm = one_lot_cost(settings, market, day)
        available = orders.available_funds()
        covered = available >= cost
        fits = cost <= settings.live.capital_allocation
        return (covered and fits), (f"1 lot ({lot}) ATM {atm:.0f} exp {expiry} needs ~Rs {cost:,.0f}: "
                                    f"funds {'cover' if covered else 'DO NOT cover'} it; "
                                    f"{'within' if fits else 'ABOVE'} allocation Rs {settings.live.capital_allocation:,.0f}")
    checks["funds"] = _check(funds)

    def reconciliation():
        state = data_dir / day / "live_state.json"
        if state.exists():
            book = json.loads(state.read_text(encoding="utf-8"))
            if book.get("halted"):
                # Codex round 4: the halt reason can carry broker exception text; it stays in
                # live_state.json and is never copied into the artifact or the log.
                return False, "today's live record is halted (reason in live_state.json)"
            if book.get("unknown_entry") or any(t.get("state") in ("OPEN", "PENDING_ENTRY")
                                                for t in book.get("trades", [])):
                return False, "today's live record has an open or pending trade"
        probe = data_dir / day / ".gate_write_probe"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, "no open/pending trade, no halt, data folder writable"
    checks["reconciliation"] = _check(reconciliation)
    return checks


def build_payload(settings: Settings, checks: dict, now: datetime, root: Path, data_dir: Path) -> dict:
    return {"schema": preopen.SCHEMA, "day": now.date().isoformat(), "created_at": now.isoformat(),
            "status": "PASS" if checks and all(c["ok"] for c in checks.values()) else "FAIL",
            "checks": checks, "code": preopen.file_hashes(root),
            "reprice_enabled": settings.live.entry_reprice_enabled,
            "capital_allocation": settings.live.capital_allocation,
            "paper_mode": settings.live.paper_mode,
            "live_stop_present": (data_dir / "LIVE_STOP").exists()}      # recorded only, never changed


INDETERMINATE = 3                         # today's artifact or the key exists but could not be read


def _read_bytes(path: Path):
    """Bytes, ABSENT when the file does not exist, None when it exists but cannot be read (a Windows
    sharing violation that outlasts the retries, access denied, ...)."""
    for attempt in range(10):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return ABSENT
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
        except OSError:
            return None
    return None


ABSENT = object()


def artifact_state(settings: Settings, now: datetime, data_dir: Path, root: Path) -> str:
    """rc-.44 (Codex 18 Nov round 4): 'PASS' = today's valid PASS; 'NOT_PASS' = confirmed absent or
    invalid (safe to write); 'UNKNOWN' = the artifact or the key exists but could not be read, so a
    valid PASS cannot be ruled out and the run must write NOTHING. The check runs on one snapshot of
    the bytes, so a read failing inside verify() can never turn a PASS into 'invalid'."""
    try:
        return _artifact_state(settings, now, data_dir, root)
    except Exception:                       # cannot decide = cannot rule out a PASS: write nothing
        return "UNKNOWN"


def _artifact_state(settings: Settings, now: datetime, data_dir: Path, root: Path) -> str:
    import tempfile
    key = _read_bytes(preopen.default_key_path())
    if key is None:
        return "UNKNOWN"
    key = None if key is ABSENT or len(key) < 32 else key
    path = preopen.artifact_path(data_dir, now.date().isoformat())
    raw = _read_bytes(path)
    if raw is None:
        return "UNKNOWN"
    if raw is ABSENT or key is None:
        return "NOT_PASS"

    # Codex rounds 5-6: preopen.file_hashes turns an I/O error into "MISSING", which would look like a
    # code change. The tracked files are read ONCE here (exists but unreadable = UNKNOWN) and verify()
    # runs against private copies of exactly those bytes, so no read inside verify() can fail.
    code = {rel: _read_bytes(root / rel) for rel in preopen.TRACKED_FILES}
    if any(data is None for data in code.values()):
        return "UNKNOWN"
    with tempfile.TemporaryDirectory() as folder:
        snapshot_root = Path(folder) / "code"
        for rel, data in code.items():
            if data is not ABSENT:
                target = snapshot_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        snapshot = Path(folder) / path.name
        snapshot.write_bytes(raw)
        try:
            reason = preopen.verify(snapshot, key, now, root=snapshot_root,
                                    reprice_enabled=settings.live.entry_reprice_enabled,
                                    capital_allocation=settings.live.capital_allocation)
        except (TypeError, ValueError, AttributeError, KeyError):
            # Codex round 9: a malformed field (e.g. a non-ASCII signature makes compare_digest raise)
            # is a confirmed format error, so the retry may repair it; only READ failures are UNKNOWN.
            return "NOT_PASS"
    if reason is None:
        return "PASS"
    if reason.startswith("engine code changed"):
        # Codex round 7: compare against hashes of the captured bytes directly; if they match the
        # artifact, the mismatch came from re-reading the private copies (an I/O failure).
        import hashlib
        captured = {rel: ("MISSING" if data is ABSENT else hashlib.sha256(data).hexdigest())
                    for rel, data in code.items()}
        try:
            recorded = json.loads(raw.decode("utf-8"))["payload"]["code"]
        except (ValueError, UnicodeDecodeError, KeyError, TypeError):
            return "NOT_PASS"
        return "UNKNOWN" if recorded == captured else "NOT_PASS"
    if "unreadable or malformed" in reason:
        try:                                # only bytes that really are malformed count as NOT_PASS
            document = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return "NOT_PASS"
        if isinstance(document, dict) and isinstance(document.get("payload"), dict):
            return "UNKNOWN"                # well-formed bytes reported unreadable: an I/O failure
    return "NOT_PASS"


def existing_pass(settings: Settings, now: datetime, data_dir: Path, root: Path) -> bool:
    """Codex 13 Nov: once today has a valid signed PASS, later runs (the 09:20 trigger, a manual run)
    never touch it. A later run could otherwise turn PASS into FAIL because the engine's own position
    is open, or fail to replace it and leave a stale verdict. Stopping real entries during the day is
    the operator's LIVE_STOP, not the pre-open gate."""
    try:
        key = preopen.load_key(preopen.default_key_path())
        path = preopen.artifact_path(data_dir, now.date().isoformat())
        return key is not None and preopen.verify(
            path, key, now, root=root, reprice_enabled=settings.live.entry_reprice_enabled,
            capital_allocation=settings.live.capital_allocation) is None
    except Exception:                       # anything odd = no valid PASS: run the checks again
        return False


def _log(text: str) -> None:
    """Codex 13 Nov: the log is informational. A locked/denied/full log never changes the gate's
    outcome or exit status (the artifact is the record the engine reads)."""
    print(text)
    try:
        log = PROJECT_ROOT / "logs" / "preopen_gate.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    except OSError as error:
        print(f"(gate log not written: {type(error).__name__})")


BUSY = 2                                  # another gate run holds today's lock: this run wrote nothing


class RunLock:
    """rc-.44: one gate run at a time per day (the 15-minute retries, a manual run, StartWhenAvailable
    after a wake). An OS byte-range lock on data/<day>/.preopen_gate.lock: released by the OS when the
    process exits or dies, so a crashed run never leaves a stale lock. Not acquired = write nothing."""

    def __init__(self, path: Path):
        self.path, self.handle = path, None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:                                                      # pragma: no cover
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            self.handle.close()
            self.handle = None


TOO_LATE = 4                              # a scheduled run started after SCHEDULED_CUTOFF: nothing written
SCHEDULED_CUTOFF = "10:30"                # owner 18 Nov: automatic retries until 10:30 IST
PUBLISH_MARGIN = timedelta(seconds=15)    # > preopen.write_artifact's worst-case replace retries


def _after_cutoff(at: datetime) -> bool:
    """Codex round 7: the full time, so 10:30:01 is already late."""
    hour, minute = map(int, SCHEDULED_CUTOFF.split(":"))
    return (at.hour, at.minute, at.second, at.microsecond) > (hour, minute, 0, 0)


def _too_late(now: datetime) -> int:
    _log(f"{now:%Y-%m-%d %H:%M:%S} PRE-OPEN GATE: scheduled run past the {SCHEDULED_CUTOFF} cutoff "
         "(delayed start or slow checks); this run writes nothing")
    return TOO_LATE


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--scheduled", action="store_true",
                        help="started by the Windows task: no result after the 10:30 cutoff")
    args = parser.parse_args(argv if argv is not None else [])
    settings = load_settings()
    now = now_ist()
    data_dir = settings.storage.data_path()
    # Codex round 5: StartWhenAvailable can launch a missed trigger after a wake; a scheduled run
    # after the approved window writes nothing. A manual run (no flag) is the owner's decision.
    if args.scheduled and _after_cutoff(now):
        return _too_late(now)
    lock = RunLock(data_dir / now.date().isoformat() / ".preopen_gate.lock")
    try:
        locked = lock.acquire()
    except OSError:
        locked = False
    if not locked:
        _log(f"{now:%Y-%m-%d %H:%M:%S} PRE-OPEN GATE: another gate run is in progress; "
             "this run writes nothing")
        return BUSY
    try:
        return _run(settings, now, data_dir, scheduled=args.scheduled)
    finally:
        lock.release()


def _unknown(now: datetime) -> int:
    _log(f"{now:%Y-%m-%d %H:%M:%S} PRE-OPEN GATE: today's result or the gate key exists but cannot be "
         "read; this run writes nothing (a valid PASS is never overwritten)")
    return INDETERMINATE


def _run(settings: Settings, now: datetime, data_dir: Path, scheduled: bool = False) -> int:
    state = artifact_state(settings, now, data_dir, PROJECT_ROOT)
    if state == "PASS":
        _log(f"{now:%Y-%m-%d %H:%M:%S} PRE-OPEN GATE: today's signed PASS already exists; "
             "this run changes nothing (retry only)")
        return 0
    if state == "UNKNOWN":
        return _unknown(now)
    try:
        from app.live.orders import UpstoxOrderClient
        market, orders = MarketReads(settings), UpstoxOrderClient(settings)
        checks = run_checks(settings, market=market, orders=orders, now=now, root=PROJECT_ROOT, data_dir=data_dir)
    except Exception as error:                       # cannot even build the clients: FAIL
        checks = {"setup": {"ok": False, "detail": safe_error(error)}}
    payload = build_payload(settings, checks, now, PROJECT_ROOT, data_dir)
    path = preopen.artifact_path(data_dir, payload["day"])
    # rc-.44: re-check just before writing. A valid PASS that appeared while the checks ran (from a
    # run outside this lock, e.g. an older gate version) is never replaced, by a FAIL or a new PASS.
    # Codex 18 Nov (round 3): checked at the CURRENT time, not this run's start (a PASS written by
    # another process after a slow run must not look like a future artifact and be overwritten).
    state = artifact_state(settings, now_ist(), data_dir, PROJECT_ROOT)
    if state == "PASS":
        _log(f"{now:%Y-%m-%d %H:%M:%S} PRE-OPEN GATE: a valid PASS appeared during this run; "
             "it is kept and this run writes nothing")
        return 0
    if state == "UNKNOWN":
        return _unknown(now)
    try:
        # Codex round 4: a key file that exists is never replaced (only a confirmed-absent key is
        # created); an existing but unreadable or short key means nothing is written.
        key_path = preopen.default_key_path()
        if key_path.exists():
            key = preopen.load_key(key_path)
            if key is None:
                raise OSError("pre-open gate key unreadable; not replaced")
        else:
            key = preopen.load_or_create_key(key_path)
        # Codex rounds 7-8: the cutoff is checked last, immediately before publication, with a margin
        # longer than write_artifact's worst-case replace retries (~10.5 s), so a scheduled PASS is
        # never published after 10:30:00.
        if scheduled and _after_cutoff(now_ist() + PUBLISH_MARGIN):
            return _too_late(now)
        preopen.write_artifact(path, payload, key)
        written = str(path)
    except OSError as error:
        # Codex 13 Nov: controlled failure. Nothing valid is written, so the engine stays blocked.
        payload["status"] = "FAIL"
        written = f"NOT WRITTEN ({safe_error(error)}); real entries stay blocked"
    lines = [f"{now:%Y-%m-%d %H:%M:%S} PRE-OPEN GATE {payload['status']} -> {written}"]
    lines += [f"  {name:15} {'PASS' if c['ok'] else 'FAIL'}  {c['detail']}" for name, c in checks.items()]
    lines.append(f"  LIVE_STOP present: {payload['live_stop_present']} (never changed by the gate)")
    _log("\n".join(lines))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
