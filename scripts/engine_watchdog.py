"""Engine watchdog (9 Nov 2026). Task Scheduler runs it every minute in market hours.

Relaunches the daily engine after a crash or a failed start, through the same
scheduled task (`Nifty50-Paper-Analysis`), so the same .env, logs and locks
apply. It never runs a second engine: it acts only when both session locks are
free. The restarted engine reconciles the day's live record with Upstox (open
positions, today's engine-tagged orders) and resumes or closes every position.

Evidence of a crash: today's run manifest still RUNNING with its lock free (the
process died), or a non-zero exit recorded by scheduled_session.py. A clean end
or a deliberate stop exits 0 and is left alone. Relaunches are spaced out
(2, 4, 8, 15, 30 min) and capped per day; past the cap, an open live position
is closed by the engine's own forced close, and the owner is alerted.

Never edits .env or PAPER_MODE. Places orders only through the live executor's
forced close (dry run when PAPER_MODE=true). No credentials in output.
"""
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENGINE_TASK = "Nifty50-Paper-Analysis"
MAX_RELAUNCHES = 6
RELAUNCH_GAPS_MINUTES = (2, 4, 8, 15, 30, 30)
START_AFTER = (9, 6)             # the 09:05 task owns the first start
STOP_BEFORE_CLOSE = timedelta(minutes=5)
# A forced close that is not confirmed flat (lock busy, broker down) is tried again.
MAX_FLATTENS = 3
FLATTEN_GAP = timedelta(minutes=2)


@dataclass(frozen=True)
class Facts:
    now: datetime
    trading_day: bool
    close_at: datetime | None
    engine_running: bool         # a session lock is held
    run_state: str               # latest manifest today: "", "RUNNING", "CLOSED", ...
    exit_code: int | None        # last scheduled exit today (None = none recorded)
    exit_at: datetime | None
    relaunches: int
    last_launch: datetime | None
    gave_up: bool                # forced close confirmed flat
    live_open: bool              # today's live record holds an open/pending trade
    flatten_attempts: int = 0
    last_flatten: datetime | None = None


def decide(f: Facts) -> tuple[str, str]:
    """("none" | "relaunch" | "flatten", reason). Pure: no I/O."""
    if not f.trading_day or f.close_at is None:
        return "none", "no session today"
    if (f.now.hour, f.now.minute) < START_AFTER:
        return "none", "before the scheduled start"
    if f.engine_running:
        return "none", "engine running"
    crashed = f.run_state == "RUNNING"            # manifest left open: the process died
    failed = f.exit_code not in (None, 0) and (f.last_launch is None or f.exit_at is None
                                               or f.exit_at >= f.last_launch)
    if not (crashed or failed):
        return "none", "engine stopped cleanly" if f.exit_code == 0 else "no crash evidence"
    closing = f.now >= f.close_at - STOP_BEFORE_CLOSE
    if closing or f.relaunches >= MAX_RELAUNCHES:
        # Too late to resume trading, or relaunches used up: recovery-only close. Run on
        # crash evidence even when the record looks flat: a BUY can reach the broker
        # before it is saved, and an unreadable record is not proof of flat. The close
        # reconciles the order book and positions first; it is done once confirmed.
        if not f.gave_up and f.flatten_attempts < MAX_FLATTENS:
            if f.last_flatten is not None and f.now < f.last_flatten + FLATTEN_GAP:
                return "none", "waiting before the next forced close"
            why = "crashed near the close" if closing else f"{f.relaunches} relaunches used"
            return "flatten", f"{why}; closing the live position"
        return "none", "session closing" if closing else "relaunch limit reached"
    if f.last_launch is not None:
        gap = timedelta(minutes=RELAUNCH_GAPS_MINUTES[min(f.relaunches, len(RELAUNCH_GAPS_MINUTES)) - 1]
                        if f.relaunches else 0)
        if f.now < f.last_launch + gap:
            return "none", "waiting before the next relaunch"
    return "relaunch", "crashed (run left RUNNING)" if crashed else f"exit code {f.exit_code}"


# ----------------------------------------------------------------- facts (I/O)

def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _lock_free(path: Path) -> bool:
    from app.utils.session_lock import SessionLock
    lock = SessionLock(path)
    try:
        if not lock.acquire():
            return False
    except OSError:
        return False                 # unknown: treated as held, never a second engine
    lock.release()
    return True


def _latest_run_state(root: Path, day: str) -> str:
    latest, state = "", ""
    for path in (root / "runs").glob("*.json"):
        record = _read_json(path)
        if record.get("day") == day and str(record.get("started_at", "")) >= latest:
            latest, state = str(record.get("started_at", "")), str(record.get("state", ""))
    return state


def _live_open(folder: Path) -> bool:
    for name in ("live_state.json", "live_state_dry.json"):
        record = _read_json(folder / name)
        if any(t.get("state") in ("OPEN", "PENDING_ENTRY") for t in record.get("trades", [])):
            return True
    return False


def gather(settings, now: datetime, state: dict) -> Facts:
    from app.broker.upstox import UpstoxClient
    from app.market_data.session import MarketCalendar
    root = settings.storage.data_path()
    day = now.date().isoformat()
    if state.get("calendar_day") != day:
        client = UpstoxClient(settings)
        try:
            window = MarketCalendar(settings, client).window(now.date())
        finally:
            client.session.close()
        if "unavailable" in window.source:   # no calendar: weekdays outside configured holidays
            trading = now.weekday() < 5 and day not in settings.risk.exchange_holidays
        else:
            trading = window.is_trading_day
        state.update(calendar_day=day, trading=trading, close_at=window.close_at.isoformat())
    exit_record = _read_json(root / day / "engine_exit.json")
    return Facts(
        now=now, trading_day=bool(state.get("trading")),
        close_at=datetime.fromisoformat(state["close_at"]) if state.get("close_at") else None,
        engine_running=not (_lock_free(root / "RUNNING.lock") and _lock_free(root / "SCHEDULED.lock")),
        run_state=_latest_run_state(root, day),
        exit_code=exit_record.get("returncode"),
        exit_at=datetime.fromisoformat(exit_record["at"]) if exit_record.get("at") else None,
        relaunches=int(state.get("relaunches", 0)),
        last_launch=datetime.fromisoformat(state["last_launch"]) if state.get("last_launch") else None,
        gave_up=bool(state.get("gave_up")),
        live_open=_live_open(root / day),
        flatten_attempts=int(state.get("flatten_attempts", 0)),
        last_flatten=datetime.fromisoformat(state["last_flatten"]) if state.get("last_flatten") else None)


# ----------------------------------------------------------------- actions

def relaunch() -> bool:
    """Start the daily engine task (same action, .env and logs). IgnoreNew prevents doubles."""
    result = subprocess.run(["schtasks", "/Run", "/TN", ENGINE_TASK], capture_output=True, text=True)
    return result.returncode == 0


QUOTE_MAX_AGE = timedelta(minutes=5)


def quote_fresh(row: dict, now: datetime | None = None) -> bool:
    """The quote's last trade (epoch ms) is within QUOTE_MAX_AGE of now."""
    from app.utils.time_utils import IST, now_ist
    try:
        traded = datetime.fromtimestamp(int(str(row.get("last_trade_time"))) / 1000, IST)
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    now = now or now_ist()
    return timedelta(0) <= now - traded <= QUOTE_MAX_AGE


def rest_quote(settings):
    """Executable side from Upstox's REST quote (no feed runs here): best bid for a SELL,
    best ask for a BUY. None when missing; never invented. Returns (client, quote)."""
    from app.broker.upstox import UpstoxClient
    client = UpstoxClient(settings)

    def quote(instrument: str, side: str) -> float | None:
        try:
            payload = client._request("GET", "/market-quote/quotes", headers=client._auth_headers(),
                                      timeout=(3, 5), params={"instrument_key": instrument})
            data = client._payload_data(payload, expect_list=False)
        except Exception:
            return None
        for row in data.values() if isinstance(data, dict) else ():
            if isinstance(row, dict) and row.get("instrument_token") == instrument:
                if not quote_fresh(row):
                    return None         # stale or undated: never priced from it
                book = (row.get("depth") or {}).get("buy" if side == "SELL" else "sell") or []
                price = book[0].get("price") if book and isinstance(book[0], dict) else None
                return float(price) if isinstance(price, (int, float)) and price > 0 else None
        return None
    return client, quote


def flatten(settings, now: datetime, notify) -> bool:
    """Close any live position with the engine's own forced close, holding the session lock."""
    from app.live import executor as live_executor
    from app.utils.session_lock import SessionLock
    lock = SessionLock(settings.storage.data_path() / "RUNNING.lock")
    try:
        if not lock.acquire():
            return False
    except OSError:
        return False
    client = None
    try:
        client, quote = rest_quote(settings)
        live = live_executor.build(settings, notify, now.date())
        live.quote_source = quote                    # dry fills and exit prices: real quotes only
        live.premium_source = lambda instrument: quote(instrument, "SELL")
        live.start()
        flat = live.close_all("WATCHDOG_GAVE_UP: engine kept crashing", 120)
        # Confirmed only on records it could trust: an unreadable trade or order record,
        # or a reconciliation that could not read the broker, is not proof of flat.
        # 23 Nov (rc-.46): START's own result, not the (possibly older) latched halt text.
        untrusted = (not getattr(live, "reconciled", False) or "UNREADABLE" in live.book.halted
                     or live.persist_failed
                     or getattr(live.orders, "failed", ""))
        return bool(flat and not untrusted)
    finally:
        if client is not None:
            client.session.close()
        lock.release()


def run(now: datetime | None = None) -> int:
    from app.alerts.manager import AlertManager
    from app.config.settings import load_settings
    from app.utils.durable_artifacts import atomic_json
    from app.utils.time_utils import now_ist
    settings = load_settings()
    now = now or now_ist()
    root = settings.storage.data_path()
    state_path = root / now.date().isoformat() / "watchdog.json"
    state = _read_json(state_path)
    if not state and state_path.exists():
        # An existing record that cannot be read (locked, corrupt) is not a fresh day:
        # counters and caps would reset. No action until it reads again (fail closed).
        print(f"{now:%H:%M} skipped: watchdog record unreadable")
        return 1
    facts = gather(settings, now, state)
    action, reason = decide(facts)
    if action != "none":
        # The attempt is reserved durably BEFORE acting: a lost write can never
        # bypass the spacing or the daily cap. Unrecordable = no action (fail closed).
        if action == "relaunch":
            state.update(relaunches=facts.relaunches + 1, last_launch=now.isoformat())
        else:
            state.update(flatten_attempts=facts.flatten_attempts + 1, last_flatten=now.isoformat())
        try:
            atomic_json(state_path, state)
        except OSError as error:
            print(f"{now:%H:%M} {action} skipped: watchdog state not writable ({type(error).__name__})")
            return 1
    manager = AlertManager(settings)
    try:
        if action == "relaunch":
            ok = relaunch()
            manager.notify("[PAPER] engine watchdog: relaunch" if settings.live.paper_mode
                           else "LIVE: engine watchdog: relaunch",
                           f"{reason}. Relaunch {facts.relaunches + 1}/{MAX_RELAUNCHES} "
                           f"{'started' if ok else 'FAILED to start'} at {now:%H:%M}. The engine "
                           "reconciles positions and orders with Upstox before any new entry.")
        elif action == "flatten":
            ok = flatten(settings, now, lambda subject, body: manager.notify(subject, body))
            attempts = facts.flatten_attempts + 1
            # Done only when confirmed flat; otherwise tried again (MAX_FLATTENS, FLATTEN_GAP apart).
            state.update(gave_up=ok)
            manager.notify("LIVE: engine watchdog gave up" if not settings.live.paper_mode
                           else "[PAPER] engine watchdog gave up",
                           f"{reason}. Live position "
                           + ("closed." if ok else f"NOT confirmed closed (attempt {attempts}/{MAX_FLATTENS}); "
                              "the exchange stop stays - check Upstox.")
                           + " No more relaunches today.")
        state.update(last_check=now.isoformat(), last_action=action, last_reason=reason)
        try:
            atomic_json(state_path, state)
        except OSError:
            pass                        # the attempt itself was already reserved above
    finally:
        manager.close()
    print(f"{now:%H:%M} {action}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
