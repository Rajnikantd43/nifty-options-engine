"""Read-only shadow-agent monitor for the VS Code integrated terminal."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config.settings import load_settings
from app.utils.time_utils import now_ist
from intel.config import load_config as load_intel_config
from intel.store import IntelStore


AGENT_INPUTS = {
    "market_monitor": "source_health, feed",
    "regime": "market_regime, market_sentiment",
    "global_cues": "gift_context (GIFT proxy); optional global_cues",
    "news": "news_context (status/count metadata; no headline interpretation)",
    "tradingview_monitor": "tradingview (not connected yet)",
    "chart_pattern": "closed 5-minute candles",
    "critique": "production decision, production notes",
    "evidence": "source_health, production decision",
}
TASK_NAME = "Nifty50-Paper-Analysis"


def parse_task_schedule(output):
    """Extract only task state and next-run time from schtasks output."""
    values = {}
    for field in ("Scheduled Task State", "Next Run Time"):
        match = re.search(rf"^{re.escape(field)}:\s*(.*?)\s*$", output, re.MULTILINE | re.IGNORECASE)
        if match:
            values[field] = match.group(1)
    return {"state": values.get("Scheduled Task State", "UNKNOWN"),
            "next_run": values.get("Next Run Time", "UNKNOWN")}


def task_schedule():
    """Read the installed daily task without changing or starting it."""
    try:
        result = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", TASK_NAME, "/FO", "LIST", "/V"],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"state": "UNKNOWN", "next_run": "UNKNOWN"}
    if result.returncode != 0:
        return {"state": "NOT FOUND", "next_run": "UNKNOWN"}
    return parse_task_schedule(result.stdout)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_latest(data_dir):
    """Read the heartbeat and newest parseable cycle report without side effects."""
    data_dir = Path(data_dir)
    heartbeat = _read_json(data_dir / "runtime_status.json") or {}
    reports = sorted((data_dir / "shadow_agents").glob("????-??-??/cycle-*.json"), reverse=True)
    for path in reports:
        report = _read_json(path)
        if report is not None:
            return heartbeat, report, path
    return heartbeat, None, None


def load_public_feed_monitor(config_path=ROOT / "intel" / "intel_config_multisource.json"):
    """Read the independent collector heartbeat and latest public-feed evidence."""
    try:
        config = load_intel_config(config_path)
    except (OSError, ValueError):
        return {}, [], {}
    status = _read_json(config.data_dir / "collector_status.json") or {}
    feed_config = config.sources.get("public_news_feeds")
    feeds = feed_config.options.get("feeds", []) if feed_config else []
    outputs, polls = {}, {}
    try:
        for record in IntelStore(config.data_dir).read("public_news_feeds"):
            payload = record.get("payload") or {}
            feed_id = payload.get("feed_id")
            if not feed_id:
                continue
            if "headline" in payload:
                old = outputs.get(feed_id)
                if old is None or record["observed_at"] > old["observed_at"]:
                    outputs[feed_id] = {"headline": payload["headline"],
                                        "observed_at": record["observed_at"],
                                        "published_at": payload.get("published_at"),
                                        "url": payload.get("url")}
            elif "items_seen" in payload:
                old = polls.get(feed_id)
                if old is None or record["observed_at"] > old["observed_at"]:
                    polls[feed_id] = {"observed_at": record["observed_at"],
                                      "items_seen": payload.get("items_seen", 0),
                                      "items_stored": payload.get("items_stored", 0)}
    except OSError:
        pass
    return status, feeds, {"outputs": outputs, "polls": polls}


def render_dashboard(heartbeat, report, report_path, enabled, data_dir,
                     email_status=None, task_info=None, now=None,
                     intel_status=None, public_feeds=None, feed_records=None):
    """Render status, field mappings and the latest per-agent result."""
    email_status = email_status or {}
    task_info = task_info or {"state": "UNKNOWN", "next_run": "UNKNOWN"}
    now = now or now_ist()
    lines = [
        "SHADOW AGENTS | READ ONLY | execution_enabled=false",
        f"Configured: {'ENABLED' if enabled else 'DISABLED'} | Data: {Path(data_dir).name}/",
    ]
    lines.append(f"Auto-start task: {task_info['state']} | next run: {task_info['next_run']}")
    email_channel = "enabled" if email_status.get("enabled") else "disabled"
    email_ready = "ready" if email_status.get("ready") else "not ready"
    lines.append(f"Trading-agent email alerts: {email_channel}, {email_ready} | warning/block transitions only")
    lines.append("Public-feed email alerts: not configured | headlines are shown in this monitor")
    _render_public_feed_status(lines, intel_status or {}, public_feeds or [], feed_records or {}, now)
    if heartbeat:
        heartbeat_fresh = False
        try:
            age = (now - datetime.fromisoformat(heartbeat["timestamp"])).total_seconds()
            heartbeat_fresh = 0 <= age <= 15
        except (KeyError, TypeError, ValueError):
            pass
        online = heartbeat.get("running") is True and heartbeat_fresh
        lines.append(
            "Session: {state} feed={feed} heartbeat={timestamp}".format(
                state="ONLINE" if online else "OFFLINE",
                feed=heartbeat.get("feed", "UNKNOWN"),
                timestamp=heartbeat.get("timestamp", "UNKNOWN"),
            )
        )
        worker = heartbeat.get("shadow_agents") or {}
        schedule = heartbeat.get("analysis_schedule") or {}
        phase = worker.get("active_phase") or "none"
        active = worker.get("active_agent") or "none"
        cycle_state = worker.get("cycle_state", "REST")
        if not online:
            pipeline = "OFFLINE"
        elif not worker.get("enabled", True):
            pipeline = "DISABLED"
        elif cycle_state == "WORKING":
            pipeline = "WORKING"
        elif worker.get("pending_cycles", 0):
            pipeline = "QUEUED"
        else:
            pipeline = cycle_state
        lines.append(
            "Pipeline: {state} | phase={phase} | active_agent={active} | pending={pending}".format(
                state=pipeline, phase=phase, active=active,
                pending=worker.get("pending_cycles", 0),
            )
        )
        if online and schedule.get("next_cycle_at"):
            lines.append(f"Next analysis cycle: {schedule['next_cycle_at']} ({schedule.get('interval_minutes', '?')}m cadence)")
        elif online and schedule.get("next_market_open_at"):
            lines.append(f"Rest until next market session: {schedule['next_market_open_at']}")
        elif not online and task_info.get("state", "").upper() == "ENABLED":
            lines.append("Agent runtime is offline; Windows will launch the app at the task's next run if prerequisites pass.")
        lines.append(
            "Worker: enabled={enabled} completed={completed} dropped={dropped} last_error={error} email={email}".format(
                enabled=worker.get("enabled", "UNKNOWN"),
                completed=worker.get("completed", "UNKNOWN"),
                dropped=worker.get("dropped", "UNKNOWN"),
                error=worker.get("last_error") or "none",
                email=(worker.get("last_agent_notification") or {}).get("status", "UNKNOWN"),
            )
        )
    else:
        lines.append("Session: no runtime heartbeat found")
        worker = {}
        online = False

    if report is None:
        lines.extend(["Latest report: none found", "Waiting for the first shadow cycle."])
        _render_agent_rows(lines, {}, worker, online, None)
        return "\n".join(lines)

    try:
        display_path = Path(report_path).relative_to(data_dir)
    except (TypeError, ValueError):
        display_path = report_path
    lines.append(f"Latest report: {display_path}")
    lines.append(f"Snapshot: {report.get('snapshot_time', 'UNKNOWN')} | decision={report.get('production_decision', 'UNKNOWN')}")
    shadow = report.get("shadow_agents")
    if not isinstance(shadow, dict):
        lines.append("Agent outputs: this report predates the child-agent integration.")
        alerts = {}
    else:
        alerts = {item.get("name"): item for item in shadow.get("alerts", []) if isinstance(item, dict)}
        summary = shadow.get("summary") or {}
        lines.append(
            "Agent totals: warnings={warning_count} blocked={blocked_count} info={info_count}".format(
                warning_count=summary.get("warning_count", 0),
                blocked_count=summary.get("blocked_count", 0),
                info_count=summary.get("info_count", 0),
            )
        )
    _render_agent_rows(lines, alerts, worker, online, report)
    return "\n".join(lines)


def _render_public_feed_status(lines, intel_status, feeds, records, now):
    """Show independent overnight feed polling separately from trading agents."""
    state = intel_status.get("state", "NOT STARTED")
    updated = intel_status.get("updated_at")
    try:
        age = (now - datetime.fromisoformat(updated)).total_seconds()
        if age < 0 or age > 45:
            state = "STALE/OFFLINE"
    except (TypeError, ValueError):
        if state == "RUNNING":
            state = "STALE/OFFLINE"
    lines.append(f"Overnight news/social collector: {state} | updated={updated or 'never'}")
    source_status = (intel_status.get("sources") or {}).get("public_news_feeds") or {}
    lines.append(
        "  Current/last feed: {feed} {status} | at={at} | next_poll={next_poll} | stored={count}".format(
            feed=source_status.get("feed_id", "none"),
            status=source_status.get("state", "WAITING"),
            at=source_status.get("at", "never"),
            next_poll=source_status.get("next_poll_at", "unknown"),
            count=source_status.get("items_stored", 0),
        )
    )
    outputs = records.get("outputs") or {}
    polls = records.get("polls") or {}
    if not feeds:
        lines.append("  No public feeds configured.")
        return
    for feed in feeds:
        feed_id = feed["id"]
        poll = polls.get(feed_id) or {}
        feed_state = "OK" if poll else "WAITING"
        if source_status.get("feed_id") == feed_id and source_status.get("state") != "OK":
            feed_state = source_status["state"]
        lines.append(
            f"  [{feed_id}] {feed_state} | last_poll={poll.get('observed_at', 'never')} | "
            f"items={poll.get('items_seen', 'n/a')}"
        )
        item = outputs.get(feed_id)
        if item:
            lines.append(f"    Latest: {item['headline']} ({item['observed_at']})")


def _render_agent_rows(lines, alerts, worker, online, report):
    runtime_agents = worker.get("agents") or {}
    active_agent = worker.get("active_agent")
    lines.extend(["", "AGENTS (runtime state | latest advisory output)"])
    for name, inputs in AGENT_INPUTS.items():
        alert = alerts.get(name)
        runtime = runtime_agents.get(name) or {}
        state = ("OFFLINE" if not online else "DISABLED" if not worker.get("enabled", True)
             else "WORKING" if active_agent == name else "REST")
        alert_status = (alert or {}).get("status") or runtime.get("last_status") or "NO RESULT"
        summary = (alert or {}).get("summary") or runtime.get("last_summary") or "No output recorded yet."
        lines.append(f"[{name}] {state} | alert={alert_status}")
        lines.append(f"  Reads: {inputs}")
        lines.append(f"  Output: {summary}")
        if alert and alert.get("reasons"):
            lines.append(f"  Evidence: {'; '.join(str(reason) for reason in alert['reasons'])}")
    if report is not None:
        prediction = report.get("prediction") or {}
        challenger = report.get("challenger") or {}
        debate = report.get("debate") or {}
        lines.extend([
            "",
            f"Predictor: {prediction.get('status', 'UNKNOWN')} | {prediction.get('reason', 'volatility benchmark')}",
            f"Challenger: {challenger.get('status', 'UNKNOWN')}",
            f"CALL/PUT debate: {debate.get('status', 'UNKNOWN')} | {(debate.get('master') or {}).get('summary', 'no conclusion')}",
        ])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Watch persisted shadow-agent reports; performs no network calls.")
    parser.add_argument("--watch", action="store_true", help="refresh continuously in this terminal")
    parser.add_argument("--refresh", type=float, default=5.0, help="refresh interval in seconds (default: 5)")
    args = parser.parse_args(argv)
    if args.refresh < 1:
        parser.error("--refresh must be at least 1 second")

    settings = load_settings()
    data_dir = settings.storage.data_path()
    email_status = {"enabled": "email" in settings.alerts.channels,
                    "ready": settings.alerts.email_ready()}
    task_info = task_schedule() if os.name == "nt" else {"state": "UNKNOWN", "next_run": "UNKNOWN"}
    try:
        while True:
            heartbeat, report, path = load_latest(data_dir)
            intel_status, public_feeds, feed_records = load_public_feed_monitor()
            view = render_dashboard(heartbeat, report, path, settings.shadow_agents_enabled,
                                    data_dir, email_status, task_info,
                                    intel_status=intel_status, public_feeds=public_feeds,
                                    feed_records=feed_records)
            if args.watch:
                os.system("cls" if os.name == "nt" else "clear")
            print(view, flush=True)
            if not args.watch:
                return 0
            time.sleep(args.refresh)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())