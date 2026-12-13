"""Run the market-intelligence collector as its own process.

NOT registered with Windows Task Scheduler and NOT started by the trading
session. It refuses to run while `enabled` is false in intel/intel_config.json,
unless --dry-run points it at a scratch directory for a one-off check.

    python scripts/intel_session.py --once                 one pass, then exit
    python scripts/intel_session.py                        loop until STOP file / Ctrl+C
    python scripts/intel_session.py --dry-run DIR --once   validate into a scratch dir

Local-only helpers (no network, allowed while disabled):
    --calendar-report                  what the calendar maintainer must check next
    --verify-mappings                  check catalog keys against the STORED masters
    --features 2026-10-12T09:10+05:30  build one pre-open feature snapshot
    --quality-report 2026-10-12        write <data_dir>/reports/quality_<day>.md/.json

Network helper (needs enabled=true AND --i-have-approval; uses the source budget):
    --backfill "GLOBAL_INDEX|^GSPC" --from 2026-01-01 --to 2026-10-09

Stop a running collector by creating <data_dir>\\STOP (it is removed on start).
"""

import argparse
import json
import signal
import sys
import threading
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _calendar_report(config):
    from intel.sources import calendar as cal
    from app.utils.time_utils import IST
    events = cal.load_events(Path(config.sources["calendar"].file))
    print(json.dumps(cal.maintenance_report(events, datetime.now(IST).date()), indent=1))
    return 0


def _verify_mappings(config):
    from app.utils.time_utils import IST
    from intel.sources import global_indices, masters, mcx_crude, news_upstox
    now = datetime.now(IST)
    out = {}
    try:
        rows, info = masters.load_master(config.data_dir, "global", now)
        out["global"] = {"master": info, "catalog": global_indices.verify_catalog(rows)}
    except masters.MasterUnavailable as error:
        out["global"] = {"error": str(error)}
    try:
        rows, info = masters.load_master(config.data_dir, "MCX", now)
        out["mcx"] = {"master": info, "front_month": mcx_crude.select_front_month(rows, now)}
    except (masters.MasterUnavailable, mcx_crude.ContractSelectionError) as error:
        out["mcx"] = {"error": str(error)}
    try:
        rows, info = masters.load_master(config.data_dir, "NSE", now)
        universe = news_upstox.load_universe(ROOT / "intel" / "news_universe.json", rows)
        out["news"] = {"master": info, "companies_verified": len(universe)}
    except (masters.MasterUnavailable, news_upstox.UniverseError) as error:
        out["news"] = {"error": str(error)}
    print(json.dumps(out, indent=1, default=str))
    return 0


def _features(config, when):
    from app.utils.time_utils import IST
    from intel.features import build_pre_open, feature_store
    from intel.store import IntelStore
    decision = datetime.fromisoformat(when)
    if decision.tzinfo is None:
        print("--features needs a time with an offset, e.g. 2026-10-12T09:10+05:30", file=sys.stderr)
        return 2
    now = datetime.now(IST)
    record = build_pre_open(IntelStore(config.data_dir), decision, now)
    written = feature_store(config.data_dir, config.in_quiet_window).append(record, now=now)
    print(json.dumps({"written": written, "missing": record["payload"]["missing"]}, indent=1))
    return 0


def _backfill(config, args):
    from app.utils.time_utils import IST
    from intel.budget import ApiBudget
    from intel.collector import build_sources
    from intel.store import IntelStore
    if not args.i_have_approval:
        print("Backfill makes a live request; pass --i-have-approval once the owner approved it.",
              file=sys.stderr)
        return 3
    source_cfg = config.sources["global_indices"]
    enabled = replace(config, sources={"global_indices": replace(source_cfg, enabled=True)})
    source = build_sources(enabled)[0]
    now = datetime.now(IST)
    if config.in_network_pause(now):
        print("Inside the network pause window; try later.", file=sys.stderr)
        return 4
    budget = ApiBudget(Path(config.data_dir) / "_budget" / "global_indices.json",
                       source_cfg.max_calls_per_day, source_cfg.min_call_spacing_seconds)
    allowed, reason = budget.allow(now)
    if not allowed:
        print(f"Budget refused: {reason}", file=sys.stderr)
        return 4
    budget.reserve(now)
    source.gate.arm()
    records = source.backfill(args.backfill, date.fromisoformat(args.to_day),
                              date.fromisoformat(args.from_day), now)
    store = IntelStore(config.data_dir, quiet_guard=config.in_quiet_window)
    written = sum(store.append(r, now=now) for r in records)
    print(f"Backfill wrote {written} new records (all labelled BACKFILL).")
    return 0


def main(argv=None) -> int:
    from intel.collector import Collector, build_sources
    from intel.config import IntelConfigError, load_config

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-cycles", type=int)
    parser.add_argument("--dry-run", type=Path, metavar="DIR",
                        help="write to DIR instead of the configured data_dir (allowed while disabled)")
    parser.add_argument("--calendar-report", action="store_true")
    parser.add_argument("--verify-mappings", action="store_true")
    parser.add_argument("--features", metavar="DECISION_TIME")
    parser.add_argument("--quality-report", metavar="YYYY-MM-DD")
    parser.add_argument("--backfill", metavar="INSTRUMENT_KEY")
    parser.add_argument("--from", dest="from_day")
    parser.add_argument("--to", dest="to_day")
    parser.add_argument("--i-have-approval", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except IntelConfigError as error:
        print(f"Intel configuration error: {error}", file=sys.stderr)
        return 2
    if args.dry_run is not None:
        config = replace(config, data_dir=args.dry_run)
    if args.calendar_report:
        return _calendar_report(config)
    if args.verify_mappings:
        return _verify_mappings(config)
    if args.features:
        return _features(config, args.features)
    if args.quality_report:
        from app.utils.time_utils import IST
        from intel.quality import write_report
        path = write_report(config, date.fromisoformat(args.quality_report), datetime.now(IST))
        print(f"Quality report written: {path}")
        return 0
    if args.dry_run is None and not config.enabled:
        print("Collection is disabled (intel_config.json: enabled=false). "
              "Enabling requires owner approval.", file=sys.stderr)
        return 3
    if args.backfill:
        if args.dry_run is not None or not (args.from_day and args.to_day):
            print("--backfill needs --from/--to and the real (enabled) configuration.", file=sys.stderr)
            return 2
        return _backfill(config, args)

    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, lambda *_: stop.set())
    collector = Collector(config, build_sources(config), stop_event=stop)
    if collector.stop_path.exists():
        collector.stop_path.unlink()
    try:
        code = collector.run(max_cycles=1 if args.once else args.max_cycles)
    except Exception as error:
        # Run windowless (pythonw), stderr is discarded: keep the evidence on disk.
        collector._crash_log(error)
        raise
    if code == 1:
        print("Another intel collector is running (INTEL.lock held).", file=sys.stderr)
    else:
        print(f"Intel collector stopped: {collector.stats}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
