"""Daily data-quality report for the intelligence store. Local files only.

Reads the observation store, budget files, collector run log, feature store,
calendar and the frozen-S3 baseline. Writes
`<data_dir>/reports/quality_<day>.json` and `.md`. Sends nothing anywhere and
never edits observations. Missing data is reported as missing, never filled.
"""

import hashlib
import json
import statistics
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

from app.utils.time_utils import IST
from intel import sessions
from intel.config import IntelConfig
from intel.features import feature_store
from intel.sources import calendar as cal, global_indices as gi
from intel.store import IntelStore

ROOT = Path(__file__).resolve().parents[1]
OBSERVATION_SOURCES = ("instrument_masters", "global_indices", "mcx_crude", "news_upstox",
                       "news_upstox_map", "news_upstox_coverage", "calendar")


def _stats(values):
    if not values:
        return None
    return {"n": len(values), "min": round(min(values), 1), "median": round(statistics.median(values), 1),
            "max": round(max(values), 1)}


def _null_fields(payload, prefix=""):
    for key, value in payload.items():
        name = f"{prefix}{key}"
        if value is None:
            yield name
        elif isinstance(value, dict):
            yield from _null_fields(value, name + ".")


def source_summary(store: IntelStore, source: str, day: str, expected_interval=None):
    rows = list(store.read(source, day))
    if not rows:
        return {"records": 0}
    by_status, modes, flags, nulls, errors = {}, {}, {}, {}, {}
    ages = []
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        modes[r.get("collection_mode", "V1")] = modes.get(r.get("collection_mode", "V1"), 0) + 1
        for f in r.get("quality_flags", []):
            flags[f] = flags.get(f, 0) + 1
        for name in _null_fields(r["payload"]):
            nulls[name] = nulls.get(name, 0) + 1
        if r["status"] == "UNAVAILABLE":
            kind = r["payload"].get("error_kind") or r["payload"].get("error_type")
            errors[kind] = errors.get(kind, 0) + 1
        if r["freshness"]["age_seconds"] is not None and r["freshness"]["state"] != "SCHEDULED":
            ages.append(r["freshness"]["age_seconds"])
    observed = sorted({r["observed_at"] for r in rows})
    gaps = [(datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
            for a, b in zip(observed, observed[1:])]
    out = {"records": len(rows), "by_status": by_status, "collection_modes": modes,
           "quality_flags": flags, "null_payload_fields": nulls, "errors": errors,
           "first_observed": observed[0], "last_observed": observed[-1],
           "poll_count": len(observed), "poll_gap_seconds": _stats(gaps),
           "source_age_seconds": _stats(ages),
           "pit_eligible": sum(1 for r in rows if r.get("pit_eligible"))}
    if expected_interval:
        out["expected_interval_seconds"] = expected_interval
        out["gaps_over_2x_expected"] = sum(1 for g in gaps if g > 2 * expected_interval)
    return out


def window_violations(store: IntelStore, day: str, config: IntelConfig):
    """Records written in the quiet window, or network observations in the pause window."""
    quiet, pause = [], []
    for source in OBSERVATION_SOURCES:
        for r in store.read(source, day):
            collected = datetime.fromisoformat(r["collected_at"]).astimezone(IST)
            observed = datetime.fromisoformat(r["observed_at"]).astimezone(IST)
            if config.in_quiet_window(collected):
                quiet.append(f"{source}:{r['record_id']}")
            if source != "calendar" and config.in_network_pause(observed):
                pause.append(f"{source}:{r['record_id']}")
    return {"quiet_window_writes": quiet, "network_pause_observations": pause}


def daily_bar_coverage(store: IntelStore, day: date, keys=None):
    """For each configured daily series: was the latest expected session present (by the report day)?"""
    seen = {}
    for r in store.read("global_indices"):
        p = r["payload"]
        if p.get("bar") == "1D" and r["status"] == "OK":
            seen.setdefault(p["instrument_key"], set()).add(p["session_date"])
    out = {}
    for key, venue in gi.VENUE.items():
        if keys is not None and key not in keys:
            continue
        previous = day - timedelta(days=1)
        state = sessions.is_trading_day(venue, previous)
        while state is False:
            previous -= timedelta(days=1)
            state = sessions.is_trading_day(venue, previous)
        out[key] = {"venue": venue, "latest_expected_session": previous.isoformat() if state else None,
                    "trading_day_known": state is not None,
                    "present": previous.isoformat() in seen.get(key, set()) if state else None,
                    "sessions_stored": len(seen.get(key, set()))}
    return out


def budget_usage(data_dir: Path, config: IntelConfig, day: str):
    out = {}
    for name, source in config.sources.items():
        if not source.network:
            continue
        path = Path(data_dir) / "_budget" / f"{name}.json"
        calls = 0                       # budget is reserved before every request: no file = no request
        if path.exists():
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                calls = state["calls"] if state.get("day") == day else 0
            except (OSError, ValueError, KeyError):
                calls = "UNREADABLE"
        out[name] = {"calls": calls, "cap": source.max_calls_per_day, "enabled": source.enabled}
    return out


def collector_runs(data_dir: Path, day: str):
    path = Path(data_dir) / "collector_runs.jsonl"
    events = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("at", "").startswith(day):
                events.append(event)
    starts = [e for e in events if e["event"] == "START"]
    return {"starts": len(starts), "stops": sum(1 for e in events if e["event"] == "STOP"),
            "restarts": max(0, len(starts) - 1), "events": events[-10:]}


def s3_unchanged():
    baseline = json.loads((ROOT / "tests" / "frozen_s3_baseline.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256((ROOT / "app" / "strategies" / "s3_gap_fill.py").read_bytes()).hexdigest()
    return {"sha256": digest, "approved": digest in {e["sha256"] for e in baseline["approved"]}}


def build_report(config: IntelConfig, day: date, now: datetime):
    store = IntelStore(config.data_dir)
    key = day.isoformat()
    sources = {}
    for name in OBSERVATION_SOURCES:
        cfg = config.sources.get(name)
        sources[name] = source_summary(store, name, key, cfg.interval_seconds if cfg else None)
    features = [r for r in feature_store(config.data_dir).read("pre_open", key)]
    calendar_file = config.sources.get("calendar")
    calendar_warnings = (cal.maintenance_report(cal.load_events(Path(calendar_file.file)), day)
                         if calendar_file and calendar_file.file else None)
    return {
        "report_day": key, "generated_at": now.isoformat(), "data_dir": str(config.data_dir),
        "collection_enabled": config.enabled,
        "sources": sources,
        "daily_bar_coverage": daily_bar_coverage(
            store, day, (config.sources["global_indices"].options.get("daily")
                         if "global_indices" in config.sources else None)),
        "budget": budget_usage(config.data_dir, config, key),
        "collector_runs": collector_runs(config.data_dir, key),
        "window_isolation": window_violations(store, key, config),
        "features": [{"decision_time": r["payload"]["decision_time"], "complete": r["payload"]["complete"],
                      "missing": r["payload"]["missing"]} for r in features],
        "calendar_warnings": calendar_warnings,
        "corrupt_lines_last_read": store.corrupt_lines,
        "s3": s3_unchanged(),
    }


def to_markdown(report: dict) -> str:
    lines = [f"# Intel quality report {report['report_day']}",
             f"Generated {report['generated_at']}; collection enabled: {report['collection_enabled']}",
             f"S3 file approved/unchanged: **{report['s3']['approved']}**", "",
             "| Source | Records | Status | First | Last | Poll gap median s | Errors |", "|---|---|---|---|---|---|---|"]
    for name, s in report["sources"].items():
        if not s["records"]:
            lines.append(f"| {name} | 0 | - | - | - | - | - |")
            continue
        gap = (s["poll_gap_seconds"] or {}).get("median")
        lines.append(f"| {name} | {s['records']} | {s['by_status']} | {s['first_observed'][11:19]} | "
                     f"{s['last_observed'][11:19]} | {gap} | {s['errors'] or '-'} |")
    lines += ["", "## Budget", *[f"- {k}: {v['calls']} / {v['cap']} (enabled={v['enabled']})"
                                 for k, v in report["budget"].items()]]
    lines += ["", "## Daily bars (latest expected session present?)",
              *[f"- {k}: {v['latest_expected_session']} -> {v['present']}"
                + ("" if v["trading_day_known"] else " (trading day UNKNOWN)")
                for k, v in report["daily_bar_coverage"].items()]]
    iso = report["window_isolation"]
    feature_lines = [f"- {f['decision_time']}: complete={f['complete']} missing={sorted(f['missing'])}"
                     for f in report["features"]] or ["- none built"]
    lines += ["", "## Opening-window isolation",
              f"- writes in 09:29:30-09:31:00: {len(iso['quiet_window_writes'])}",
              f"- network observations in 09:25-09:35: {len(iso['network_pause_observations'])}",
              "", f"## Collector runs: {report['collector_runs']['starts']} starts, "
                  f"{report['collector_runs']['restarts']} restarts",
              "", "## Features", *feature_lines,
              "", "## Calendar warnings", "```", json.dumps(report["calendar_warnings"], indent=1), "```"]
    return "\n".join(lines) + "\n"


def write_report(config: IntelConfig, day: date, now: datetime) -> Path:
    report = build_report(config, day, now)
    folder = Path(config.data_dir) / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"quality_{day.isoformat()}.json").write_text(json.dumps(report, indent=1, default=str),
                                                            encoding="utf-8")
    path = folder / f"quality_{day.isoformat()}.md"
    path.write_text(to_markdown(report), encoding="utf-8")
    return path
