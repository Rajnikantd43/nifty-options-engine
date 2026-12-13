"""Read-only supervision tooling for a supervised paper session (prepared 21 Oct for 22 Oct).

Never imported by the engine; reads files only; writes only under --out.

    python -m research.supervised_session_monitor sample [--every 10] [--out DIR]
        poll data/runtime_status.json and append one JSON line per sample:
        risk-check lag/interval/checks/reason, journal/outbox/io/logging lane depth,
        drops and faults, feed state and diagnostics, AI recovery state.
        Stop it with Ctrl+C (or by closing its window).
    python -m research.supervised_session_monitor report --day 2026-10-22 [--out DIR]
        summarise the session from its journals: AI latency, alert outbox states,
        entries denied per safety latch, exits vs. plan, feed/tick gaps, stalls,
        sampled risk lag and queue depth. Writes report.json next to the samples.
"""
import argparse
import csv
import json
import re
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root, log_root  # noqa: E402
DATA = data_root()
IST = timezone(timedelta(hours=5, minutes=30))
LATCHES = ("CRITICAL_IO_UNHEALTHY", "POSITION_MONITOR_NOT_RESPONSIVE", "POSITION_MONITOR_GAP_REQUIRES_REVIEW",
           "POSITION_MONITOR_FAILED", "POSITION_LOCK_BUSY", "STALE_DECISION_PROPOSAL",
           "OPTION_CHAIN_UNAVAILABLE_AT_COMMIT", "FEED_NOT_CONNECTED", "CRITICAL_QUOTE_UNAVAILABLE",
           "RECENT_MINUTE_CANDLE_GAP", "POSITION_CHANGED_DURING_REVIEW", "DAY_ROLL_REQUIRES_RESTART",
           "Required AI review unavailable", "alert not sent", "AI_DEADLINE_OR_UNAVAILABLE",
           "paper entry cancelled")


STATUS_FRESH_SECONDS = 15          # the engine publishes status every 5 s


def _status_age(row):
    """Seconds between the engine's status timestamp and the sample; None if unknown."""
    try:
        return (datetime.fromisoformat(row["sampled_at"]) - datetime.fromisoformat(row["status_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None


def _csv(path):
    if not Path(path).exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as h:
        return list(csv.DictReader(h))


def sample(out, every, until=None):
    """`until` (HH:MM, IST) ends sampling by itself, e.g. for a scheduled run."""
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"samples-{datetime.now(IST):%Y-%m-%d}.jsonl"
    print(f"sampling every {every}s -> {target} (Ctrl+C to stop)")
    while until is None or datetime.now(IST).strftime("%H:%M") < until:
        row = {"sampled_at": datetime.now(IST).isoformat(timespec="seconds")}
        try:
            s = json.loads((DATA / "runtime_status.json").read_text(encoding="utf-8"))
            pm = s.get("position_monitor") or {}
            lanes = {k: {f: (pm.get(k) or {}).get(f) for f in ("healthy", "fault", "queued", "capacity", "dropped",
                                                                 "active_seconds", "last_duration_seconds")}
                     for k in ("journal", "external", "logging")}
            outbox = pm.get("outbox") or {}
            lanes["outbox_storage"] = outbox.get("storage")
            lanes["outbox_delivery"] = outbox.get("delivery")
            row.update(status_at=s.get("timestamp"), running=s.get("running"), feed=s.get("feed"),
                       last_tick=s.get("last_tick"), paper_position_open=s.get("paper_position_open"),
                       ai_available=s.get("ai_available"), ai_recovery=s.get("ai_recovery"),
                       risk={k: pm.get(k) for k in ("healthy", "reason", "checks", "lag_seconds",
                                                    "max_check_interval_seconds", "prior_session")},
                       outbox_fault=outbox.get("fault"), lanes=lanes,
                       feed_diag={k: (s.get("feed_diagnostics") or {}).get(k) for k in
                                  ("state", "reconnects", "silent_aborts", "last_error", "decode_errors")},
                       storage_healthy=s.get("storage_healthy"))
        except (OSError, ValueError) as error:
            row["error"] = type(error).__name__
        with open(target, "a", encoding="utf-8") as h:
            h.write(json.dumps(row, default=str) + "\n")
        time.sleep(every)


def report(day, out):
    d = DATA / day
    r = {"day": day, "generated_at": datetime.now(IST).isoformat(timespec="seconds")}
    ai = _csv(d / "ai_decisions.csv")
    lat = [float(x["latency_seconds"]) for x in ai if x.get("latency_seconds")]
    r["ai"] = {"rows": len(ai), "calls_with_latency": len(lat),
               "latency_p50": statistics.median(lat) if lat else None, "latency_max": max(lat) if lat else None,
               "over_20s": sum(x > 20 for x in lat), "errors": Counter(x["error"] for x in ai if x.get("error"))}
    box = DATA / "alert_outbox"
    docs = [json.loads(p.read_text()) for p in box.glob("*.json")] if box.exists() else []
    lag = [(x.get("results") and x["state"] == "DELIVERED") for x in docs]
    r["alert_outbox"] = {"records": len(docs), "states": Counter(x["state"] for x in docs),
                         "delivered": sum(bool(v) for v in lag),
                         "attempts": Counter(str(a.get("attempts")) for x in docs for a in x.get("results") or [])}
    text = Counter()
    for name in ("signals.csv", "blocked_outcomes.csv", "alerts.csv"):
        for row in _csv(d / name):
            blob = " ".join(str(v) for v in row.values())
            for token in LATCHES:
                if token in blob:
                    text[f"{name}:{token}"] += 1
    r["entries_denied_by_latch"] = dict(text)
    r["decisions"] = Counter(x.get("final_decision") for x in _csv(d / "signals.csv"))
    trades = _csv(d / "paper_trades.csv")
    closed = [t for t in trades if t.get("status") == "CLOSED"]
    r["exits"] = [{k: t.get(k) for k in ("position_id", "direction", "entry_spot", "exit_spot", "stop", "target1",
                                         "exit_reason", "entry_premium", "exit_premium", "total_pnl")} for t in closed]
    for e in r["exits"]:
        try:
            spot, stop, direction = float(e["exit_spot"]), float(e["stop"]), e["direction"]
            e["stop_consistent"] = (e["exit_reason"] != "STOP_LOSS" or
                                    (spot <= stop if direction == "CALL" else spot >= stop))
        except (TypeError, ValueError):
            e["stop_consistent"] = None
    r["duplicate_closed_rows"] = [k for k, n in Counter(t["position_id"] for t in closed).items() if n > 1]
    one = [x for x in _csv(d / "candles_1m.csv") if x.get("instrument_key") == "NSE_INDEX|Nifty 50"
           and x["timestamp"].startswith(day)]
    have = {x["timestamp"][11:16] for x in one}
    grid = [(datetime(2000, 1, 1, 9, 15) + timedelta(minutes=i)).strftime("%H:%M") for i in range(375)]
    r["missing_1m_bars"] = [g for g in grid if g not in have and g <= max(have, default="00:00")]
    ticks = next(Path(r"C:\NiftyData\ticks", day).glob("*.jsonl"), None) if Path(r"C:\NiftyData\ticks", day).exists() else None
    if ticks:
        recv = [datetime.fromisoformat(json.loads(x)["recv"]) for x in ticks.read_text(encoding="utf-8").splitlines() if x.strip()]
        recv = [t for t in recv if "09:15" <= t.strftime("%H:%M") < "15:30"]
        gaps = sorted(((b - a).total_seconds(), a.strftime("%H:%M:%S")) for a, b in zip(recv, recv[1:]))
        r["futures_tick_gaps"] = {"ticks": len(recv), "over_30s": sum(g > 30 for g, _ in gaps),
                                  "largest": [(round(g, 1), t) for g, t in gaps[-5:][::-1]]}
    logs = log_root()
    stalls = sorted(p.name for p in logs.glob(f"stall-{day.replace('-', '')}-*.log"))
    r["main_loop_stalls"] = stalls
    errs = Counter()
    app_log = logs / "app.log"
    if app_log.exists():
        for line in app_log.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(day) and ("| WARNING" in line or "| ERROR" in line):
                errs[re.sub(r"\d+(\.\d+)?", "#", line.split("|", 3)[-1])[:80].strip()] += 1
    r["log_warnings_top"] = errs.most_common(12)
    samples_file = out / f"samples-{day}.jsonl"
    if samples_file.exists():
        all_rows = [json.loads(x) for x in samples_file.read_text(encoding="utf-8").splitlines() if x.strip()]
        # PR09 (P0 2026-10-22): a heartbeat older than STATUS_FRESH_SECONDS at sample
        # time (or from the future) carries cached figures; it is counted, never used
        # as current risk-lag evidence.
        rows = [x for x in all_rows if _status_age(x) is not None and -2 <= _status_age(x) <= STATUS_FRESH_SECONDS]
        lags = [x["risk"]["lag_seconds"] for x in rows if x.get("risk") and isinstance(x["risk"].get("lag_seconds"), (int, float))]
        depth = [x["lanes"]["journal"]["queued"] for x in rows if x.get("lanes") and isinstance(x["lanes"]["journal"].get("queued"), int)]
        r["sampled"] = {"samples": len(all_rows), "fresh_status_samples": len(rows),
                        "stale_status_samples": len(all_rows) - len(rows),
                        "status_age_max": max((a for a in map(_status_age, all_rows) if a is not None), default=None),
                        "risk_lag_max": max(lags, default=None),
                        "risk_lag_p50": statistics.median(lags) if lags else None,
                        "max_check_interval_last": next((x["risk"].get("max_check_interval_seconds") for x in reversed(rows) if x.get("risk")), None),
                        "journal_queue_max": max(depth, default=None),
                        "faults_seen": sorted({str(v.get("fault")) for x in rows for v in (x.get("lanes") or {}).values()
                                               if isinstance(v, dict) and v.get("fault")}),
                        "risk_reasons": Counter((x.get("risk") or {}).get("reason") for x in rows)}
    out.mkdir(parents=True, exist_ok=True)
    (out / f"report-{day}.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print(json.dumps(r, indent=1, default=str))


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=("sample", "report"))
    p.add_argument("--day", default=datetime.now(IST).date().isoformat())
    p.add_argument("--every", type=float, default=10)
    p.add_argument("--until", default=None, help="HH:MM IST; sampling stops by itself")
    p.add_argument("--out", default=str(DATA / "research" / "supervised_sessions"))
    a = p.parse_args(argv)
    out = Path(a.out)
    try:
        sample(out, a.every, a.until) if a.mode == "sample" else report(a.day, out)
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
