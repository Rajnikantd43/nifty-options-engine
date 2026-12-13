"""Dry-fire order layer runner. DESCRIBES and CHECKS real orders; NEVER sends them.

    .\.venv\Scripts\python.exe scripts\dryfire_session.py --replay 2026-10-12   one finished day
    .\.venv\Scripts\python.exe scripts\dryfire_session.py                       live: watch today's
                                                                                paper journal until 15:45
Separate process: it only READS the trading session's journals and the account
balance (read-only funds API, refreshed every 30 min, never 09:25-09:35). It
writes data/<day>/dryfire_orders.csv (append-only) and data/dryfire_status.json.
Stop: Ctrl+C or create data/DRYFIRE_STOP. Create data/KILL_SWITCH to make every
new entry WOULD_REJECT (rehearses the kill switch).
"""

import argparse
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FUNDS_REFRESH = timedelta(minutes=30)
QUIET = (dtime(9, 25), dtime(9, 35))
LIVE_END = dtime(15, 45)


def _funds(settings):
    import logging
    from app.broker.upstox import BrokerError, UpstoxClient
    logging.getLogger("nifty").disabled = True        # balance never reaches the logs
    client = UpstoxClient(settings)
    try:
        value = client.funds().get("available_margin")
        return float(value) if isinstance(value, (int, float)) else None
    except BrokerError:
        return None
    finally:
        client.session.close()
        logging.getLogger("nifty").disabled = False


def _context(settings, funds, data_dir):
    from app.execution.dryfire import KILL_SWITCH_FILE, Context
    risk = settings.risk
    return Context(funds_available=funds, risk_percent=risk.max_risk_per_trade_percent,
                   daily_loss_percent=risk.max_daily_loss_percent, lot_size=risk.lot_size,
                   max_trades_per_day=risk.max_trades_per_day, entry_cutoff=risk.new_entry_cutoff_time,
                   kill_switch=(data_dir / KILL_SWITCH_FILE).exists())


def run_once(settings, day, funds, as_of=None):
    from app.execution import dryfire
    data_dir = settings.storage.data_path()
    day_dir = data_dir / day.isoformat()
    quotes = dryfire.Quotes(dryfire.read_csv(day_dir / "option_chain.csv"))
    intents = dryfire.build_intents(dryfire.read_csv(day_dir / "paper_trades.csv"), quotes,
                                    _context(settings, funds, data_dir), settings, as_of=as_of)
    written = dryfire.append_new(day_dir / "dryfire_orders.csv", intents) if day_dir.exists() else 0
    return intents, written


def summary(intents):
    for i in intents:
        failed = [c["name"] for c in i.checks if not c["passed"]]
        price = f"limit {i.limit_price}" + (f" trigger {i.trigger_price}" if i.trigger_price else "")
        print(f"{i.created_at[11:19]} {i.purpose:15s} {i.side:6s} {i.quantity:>4} x {i.symbol} {i.order_type} {price}"
              f" -> {i.verdict}{' (' + ', '.join(failed) + ')' if failed else ''}"
              f" | sim {i.sim_status}{' @ ' + str(i.sim_fill_price) if i.sim_fill_price else ''}"
              f"{' slip ' + str(i.slippage_vs_paper) if i.slippage_vs_paper is not None else ''}")
        if i.purpose == "ENTRY":
            print(f"{'':9s}real balance Rs {i.funds_available}: affordable lots {i.real_affordable_lots};"
                  f" est cost Rs {i.est_cost}, risk Rs {i.est_risk}")


def main(argv=None):
    from app.config.settings import load_settings
    from app.execution.dryfire import SEND_ENABLED
    from app.utils.runtime_status import write_status
    from app.utils.session_lock import SessionLock
    from app.utils.time_utils import now_ist

    assert SEND_ENABLED is False
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", type=date.fromisoformat)
    args = parser.parse_args(argv)
    settings = load_settings()
    data_dir = settings.storage.data_path()

    if args.replay:
        funds = _funds(settings)
        intents, written = run_once(settings, args.replay, funds)
        print(f"DRY-FIRE REPLAY {args.replay} (nothing sent). Balance used: Rs {funds} (fetched now, not on that day)")
        summary(intents)
        print(f"{written} new ledger rows -> data/{args.replay}/dryfire_orders.csv")
        return 0

    lock = SessionLock(data_dir / "DRYFIRE.lock")
    if not lock.acquire():
        print("Another dry-fire runner is active.", file=sys.stderr)
        return 1
    stop_file = data_dir / "DRYFIRE_STOP"
    stop_file.unlink(missing_ok=True)
    funds, fetched = None, None
    try:
        print("DRY-FIRE LIVE: watching today's paper journal. Nothing is ever sent.")
        while not stop_file.exists():
            now = now_ist()
            if now.time() >= LIVE_END:
                break
            in_quiet = QUIET[0] <= now.time() <= QUIET[1]
            if not in_quiet and (fetched is None or now - fetched >= FUNDS_REFRESH):
                funds, fetched = _funds(settings), now
            intents, written = run_once(settings, now.date(), funds, as_of=now)
            if written:
                summary(intents[-written:])
            write_status(data_dir / "dryfire_status.json", {
                "timestamp": now.isoformat(), "running": True, "send_enabled": False,
                "funds_known": funds is not None, "funds_fetched_at": fetched.isoformat() if fetched else None,
                "intents_today": len(intents), "written_last_cycle": written})
            time.sleep(10)
    except KeyboardInterrupt:
        pass
    finally:
        write_status(data_dir / "dryfire_status.json", {"timestamp": now_ist().isoformat(), "running": False,
                                                        "send_enabled": False})
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
