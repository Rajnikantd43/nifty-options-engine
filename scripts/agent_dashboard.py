r"""Read-only browser dashboard for every agent: status and latest output.

    .\.venv\Scripts\python.exe scripts\agent_dashboard.py          then open http://127.0.0.1:8765

* Binds to 127.0.0.1 only: nothing is reachable from other machines or the internet.
* GET only. It reads local status files and stores; it never starts, stops or
  changes anything, makes no network call and sends no alert.
* Close the terminal window (or Ctrl+C) to stop it.
"""

import argparse
import json
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import watch_shadow_agents as watch  # noqa: E402  (Copilot's monitor: shared status logic)
from app.config.settings import load_settings  # noqa: E402
from app.utils.time_utils import IST  # noqa: E402
from intel.config import load_config as load_intel_config  # noqa: E402
from intel.store import IntelStore  # noqa: E402

INTEL_CONFIG = ROOT / "intel" / "intel_config_news.json"
HEARTBEAT_FRESH_SECONDS = 15
STALLED_MAX_SECONDS = 600
# A market_news poll (OpenAI, 45 s timeout) holds the loop with no status write, so a
# 45 s threshold flickered STOPPED while the collector was healthy (15 Oct 01:05).
COLLECTOR_FRESH_SECONDS = 120
MAX_ITEMS = 12
SOURCE_LABELS = {
    "news_upstox": "Upstox company news",
    "news_sentiment": "News sentiment (shadow labels)",
    "market_news": "Market-impact news labels (NIFTY)",
    "institutional_flows": "FII / DII activity (Upstox)",
    "public_news_feeds": "Public news & social feeds",
    "official_feeds": "Official releases (RBI, SEBI, PIB, Fed, White House, ECB)",
    "official_impact": "Official-release impact labels (shadow)",
    "calendar": "Economic calendar",
    "global_indices": "Global indices",
    "mcx_crude": "MCX crude",
    "instrument_masters": "Instrument masters",
}


def _age(stamp, now):
    try:
        return (now - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return None


def _today_rows(store, source, day, hours=24):
    """Records from the last `hours` (today's and yesterday's files), so a card is not
    blank just after midnight or while a market such as MCX is closed."""
    from datetime import date as _date, timedelta as _td
    rows = []
    try:
        start = _date.fromisoformat(day)
    except ValueError:
        return rows
    for d in (start - _td(days=1), start):
        try:
            rows += list(store.read(source, d.isoformat()))
        except OSError:
            continue
    cutoff = datetime.now(IST) - _td(hours=hours)
    out = []
    for r in rows:
        try:
            if datetime.fromisoformat(r.get("observed_at")) >= cutoff:
                out.append(r)
        except (TypeError, ValueError):
            continue
    return out


# ------------------------------------------------------------ trading agents
def _reasons(review, limit=3):
    out = []
    for field, label in (("supporting_reasons", "for"), ("conflicting_reasons", "against"),
                         ("risk_flags", "risk")):
        out += [f"{label}: {r}" for r in (review.get(field) or [])[:limit]]
    return out


def latest_reviews(day_dir, report):
    """Challenger and debate cards from the LATEST COMPLETED run today, not the current
    cycle (which usually only says INTERVAL_LIMIT / NO_TRIGGER between runs)."""
    now_challenger = (report.get("challenger") or {}).get("status", "UNKNOWN")
    now_debate = (report.get("debate") or {}).get("status", "UNKNOWN")
    reviews = []
    for cycle in sorted(Path(day_dir).glob("cycle-*.json")):
        doc = watch._read_json(cycle) or {}
        ch = doc.get("challenger") or {}
        if ch.get("status") == "AVAILABLE":
            reviews.append((cycle.stem[-4:], ch))
    if reviews:
        when, ch = reviews[-1]
        review = ch.get("review") or {}
        challenger = {"alert": f"latest {when[:2]}:{when[2:]} · now {now_challenger}",
                      "output": f"{review.get('decision')} ({review.get('confidence')}) by {ch.get('model')}",
                      "details": _reasons(review) + [f"run {t[:2]}:{t[2:]} → {(c.get('review') or {}).get('decision')} "
                                                     f"({(c.get('review') or {}).get('confidence')})"
                                                     for t, c in reviews]}
    else:
        challenger = {"alert": now_challenger, "output": "No completed review yet today.", "details": []}
    debates = []
    for file in sorted(Path(day_dir).glob("debate-*.json")):
        doc = watch._read_json(file) or {}
        if doc.get("status") in ("AVAILABLE", "INCOMPLETE"):
            debates.append(doc)
    if debates:
        last = debates[-1]
        details = []
        for stage in ("independent", "rebuttal"):
            for side in ("CALL", "PUT"):
                review = ((last.get(stage) or {}).get(side) or {}).get("review") or {}
                if review:
                    details.append(f"{side} {stage}: {review.get('decision')} ({review.get('confidence')})")
                    if stage == "rebuttal":
                        details += [f"  {side} {r}" for r in _reasons(review, 2)]
        details += [f"debate {(d.get('started_at') or '')[11:16]} → {(d.get('master') or {}).get('summary')}"
                    for d in debates]
        debate = {"alert": f"latest {(last.get('started_at') or '')[11:16]} · now {now_debate}",
                  "output": f"{(last.get('master') or {}).get('summary')} — {len(debates)} debate(s) today",
                  "details": details}
    else:
        debate = {"alert": now_debate, "output": "No debate completed yet today.", "details": []}
    return challenger, debate


def trading_section(settings, now, task_cache):
    heartbeat, report, path = watch.load_latest(settings.storage.data_path())
    age = _age(heartbeat.get("timestamp"), now) if heartbeat else None
    online = bool(heartbeat) and heartbeat.get("running") is True and age is not None \
        and 0 <= age <= HEARTBEAT_FRESH_SECONDS
    # A clean shutdown writes running=false: the session ended normally (CLOSED).
    # OFFLINE is kept for a missing heartbeat or one that went stale while running.
    down = "CLOSED" if heartbeat and heartbeat.get("running") is False else "OFFLINE"
    # A heartbeat that says running but is a few minutes late means the session is
    # alive but its loop or feed is stuck (e.g. 14 Oct 11:48-11:50: the Upstox socket
    # went half-open for ~2.5 min, then reconnected). That is STALLED, not OFFLINE.
    if (heartbeat and heartbeat.get("running") is True and age is not None
            and HEARTBEAT_FRESH_SECONDS < age <= STALLED_MAX_SECONDS):
        down = "STALLED"
    worker = (heartbeat or {}).get("shadow_agents") or {}
    enabled = settings.shadow_agents_enabled
    shadow = (report or {}).get("shadow_agents")
    alerts = {a.get("name"): a for a in (shadow or {}).get("alerts", []) if isinstance(a, dict)}
    runtime = worker.get("agents") or {}
    agents = []
    for name, reads in watch.AGENT_INPUTS.items():
        alert, rt = alerts.get(name) or {}, runtime.get(name) or {}
        state = (down if not online else "DISABLED" if not worker.get("enabled", enabled)
                 else "WORKING" if worker.get("active_agent") == name else "IDLE")
        agents.append({
            "name": name, "state": state, "reads": reads,
            "alert": alert.get("status") or rt.get("last_status") or "NO RESULT",
            "output": alert.get("summary") or rt.get("last_summary") or "No output recorded yet.",
            "details": [str(r) for r in alert.get("reasons", [])][:MAX_ITEMS],
        })
    extras = []
    if report:
        prediction = report.get("prediction") or {}
        idle = down if not online else "IDLE"
        challenger_card, debate_card = latest_reviews(Path(path).parent, report)
        extras = [
            {"name": "predictor", "state": idle,
             "alert": prediction.get("status", "UNKNOWN"),
             "output": prediction.get("reason") or "volatility benchmark", "details": []},
            dict(challenger_card, name="challenger", state=idle),
            dict(debate_card, name="call_put_debate", state=idle),
        ]
    if task_cache.get("at") is None or time.monotonic() - task_cache["at"] > 60:
        task_cache.update(info=watch.task_schedule(), at=time.monotonic())
    try:
        report_name = str(Path(path).relative_to(settings.storage.data_path())) if path else None
    except ValueError:
        report_name = str(path)
    return {
        "session": {"state": "ONLINE" if online else down, "feed": heartbeat.get("feed") if heartbeat else None,
                    "heartbeat": heartbeat.get("timestamp") if heartbeat else None,
                    "ai_recovery": (heartbeat or {}).get("ai_recovery") or {},
                    "heartbeat_writer": (heartbeat or {}).get("heartbeat_writer") or {},
                    "position_monitor": (heartbeat or {}).get("position_monitor") or {},
                    "decision": (report or {}).get("production_decision"),
                    "snapshot": (report or {}).get("snapshot_time"), "report": report_name,
                    "pipeline": worker.get("cycle_state") if online else down,
                    "phase": worker.get("active_phase") if online else None,
                    "next_cycle": ((heartbeat or {}).get("analysis_schedule") or {}).get("next_cycle_at"),
                    "task": task_cache["info"], "worker_error": worker.get("last_error")},
        "agents": agents + extras,
    }


# -------------------------------------------------------------- intel agents
def intel_section(now):
    try:
        config = load_intel_config(INTEL_CONFIG)
    except Exception:
        return {"collector": {"state": "CONFIG ERROR"}, "sources": []}
    root = Path(config.data_dir)
    status = watch._read_json(root / "collector_status.json") or {}
    age = _age(status.get("updated_at"), now)
    running = status.get("state") == "RUNNING" and age is not None and 0 <= age <= COLLECTOR_FRESH_SECONDS
    store, day = IntelStore(root), now.date().isoformat()
    outputs = recent_outputs(store, day)
    sources = []
    for name, cfg in config.sources.items():
        info = (status.get("sources") or {}).get(name) or {}
        budget = watch._read_json(root / "_budget" / f"{name}.json") or {}
        raw = info.get("state")
        if not cfg.enabled:
            state = "NOT ENABLED"
        elif not running:
            state = "INACTIVE"
        elif name in (status.get("disabled_for_schema") or {}):
            state = "DISABLED (SCHEMA)"
        elif raw == "WORKING":
            state = "WORKING"
        elif raw in ("UNAVAILABLE", "PAUSED", "BUDGET"):
            state = {"UNAVAILABLE": "ERROR", "PAUSED": "PAUSED", "BUDGET": "BUDGET LIMIT"}[raw]
        elif raw == "OK":
            state = "ACTIVE"
        else:
            state = "WAITING"
        sources.append({
            "name": name, "label": SOURCE_LABELS.get(name, name), "state": state,
            "reason": info.get("reason"), "last_poll": info.get("at"), "next_poll": info.get("next_poll_at"),
            "records_last_poll": info.get("records"), "feed": info.get("feed_id"),
            "calls_today": budget.get("calls") if budget.get("day") == day else 0,
            "cap": cfg.max_calls_per_day if cfg.network else None,
            "outputs": outputs.get(name, []),
        })
    validation = watch._read_json(root / "_budget" / "live_validation.json") or {}
    return {"collector": {"state": "RUNNING" if running else ("STOPPED" if status else "NOT STARTED"),
                          "updated": status.get("updated_at"), "started": status.get("started_at"),
                          "stats": status.get("stats") or {}},
            "sources": sources,
            "validation": {"used": validation.get("used", 0), "cap": 7,
                           "passed_steps": validation.get("succeeded_steps", [])}}


def recent_outputs(store, day):
    news = [r for r in _today_rows(store, "news_upstox", day) if r["status"] == "OK"]
    labels = {(r["payload"]["article_id"], r["payload"]["article_revision"]): dict(r["payload"], labelled_at=r.get("available_at")) for r in _today_rows(store, "news_sentiment", day)
              if r["status"] == "OK"}
    out = {"news_upstox": [], "news_sentiment": [], "public_news_feeds": [], "calendar": []}
    for r in sorted(news, key=lambda r: r["source_time"] or "", reverse=True)[:MAX_ITEMS]:
        label = labels.get((r["record_id"], r["revision"])) or {}
        out["news_upstox"].append({
            "time": r["source_time"], "text": r["payload"]["A_headline"]["heading"],
            "link": r["payload"]["B_metadata"]["article_link"],
            "tag": label.get("sentiment") and f"{label['sentiment']} · {label['materiality']}"})
    headlines = {(r["record_id"], r["revision"]): r["payload"]["A_headline"]["heading"] for r in news}
    headlines.update({("public_news_feeds:" + r["record_id"], r["revision"]): r["payload"]["headline"]
                      for r in _today_rows(store, "public_news_feeds", day)
                      if r["status"] == "OK" and "headline" in r["payload"]})
    for p in list(labels.values())[-MAX_ITEMS:][::-1]:
        out["news_sentiment"].append({
            "time": p.get("labelled_at"), "text": headlines.get((p["article_id"], p["article_revision"]), p["article_id"]),
            "tag": (f"{p['sentiment']} · {p['materiality']} · {p['relevance']}" if p.get("sentiment")
                    else f"RULE: NOT ASSESSED · {p.get('relevance')}"),
            "note": f"{p.get('model', 'unknown')} / {p.get('prompt_version', 'unknown')} ? {p.get('rationale', '')}"})
    feed_items = [r for r in _today_rows(store, "public_news_feeds", day)
                  if r["status"] == "OK" and "headline" in r["payload"]]
    for r in sorted(feed_items, key=lambda r: r["observed_at"], reverse=True)[:MAX_ITEMS]:
        label = labels.get(("public_news_feeds:" + r["record_id"], r["revision"])) or {}
        # Rule records (relevance_rule) carry sentiment None on purpose: never an assessed label.
        sentiment = label.get("sentiment") or ("RULE: NOT ASSESSED" if label.get("model") == "rule"
                                               else "PENDING SENTIMENT")
        out["public_news_feeds"].append({"time": r["payload"]["published_at"], "text": r["payload"]["headline"],
                                         "link": r["payload"]["url"],
                                         "tag": f"{r['payload'].get('publisher') or ''} | {sentiment}",
                                         "note": label.get("rationale")})
    events = {}
    for r in store.read("calendar"):
        events[r["record_id"]] = r
    upcoming = sorted((r for r in events.values() if r["source_time"] and r["source_time"] >= day),
                      key=lambda r: r["source_time"])[:MAX_ITEMS]
    out["calendar"] = [{"time": r["source_time"], "text": r["payload"]["title"],
                        "tag": f"{r['payload']['status']} · time {r['payload']['time_status']}"} for r in upcoming]
    out["global_indices"] = _quote_outputs(_today_rows(store, "global_indices", day))
    out["mcx_crude"] = _quote_outputs(_today_rows(store, "mcx_crude", day))
    out["instrument_masters"] = [
        {"time": r["observed_at"], "text": f"{r['payload']['segment']} instrument list: {r['payload']['rows']:,} rows",
         "tag": f"{r['status']} · sha {r['payload']['sha256'][:12]}"}
        for r in reversed(_today_rows(store, "instrument_masters", day)) if r["status"] == "OK"][:MAX_ITEMS]
    labels = [r for r in _today_rows(store, "market_news", day) if r["status"] == "OK"
              and r["payload"].get("scope") in ("MARKET_WIDE", "INDEX_HEAVYWEIGHT", "SECTOR")]
    rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    labels.sort(key=lambda r: (rank.get(r["payload"].get("importance"), 3), -_epoch(r.get("available_at"))))
    out["market_news"] = [
        {"time": r["payload"].get("published_at") or r.get("available_at"), "text": r["payload"].get("headline", ""),
         "tag": f"{r['payload'].get('nifty_impact')} · {r['payload'].get('importance')} · {r['payload'].get('theme')}",
         "note": r["payload"].get("rationale")} for r in labels[:MAX_ITEMS]]
    # 2026-10-27: official releases and their index-impact labels (shadow only; the
    # morning-brief lean and alerts do not read them).
    official = [r for r in _today_rows(store, "official_impact", day) if r["status"] == "OK"
                and r["payload"].get("scope") in ("MARKET_WIDE", "INDEX_HEAVYWEIGHT", "SECTOR")]
    official.sort(key=lambda r: (rank.get(r["payload"].get("importance"), 3), -_epoch(r.get("available_at"))))
    out["official_impact"] = [
        {"time": r["payload"].get("published_at") or r.get("available_at"), "text": r["payload"].get("headline", ""),
         "tag": f"{r['payload'].get('publisher')} · {r['payload'].get('nifty_impact')} · {r['payload'].get('importance')}",
         "note": r["payload"].get("rationale")} for r in official[:MAX_ITEMS]]
    out["official_feeds"] = [
        {"time": r["payload"].get("published_at") or r.get("observed_at"), "text": r["payload"].get("headline", ""),
         "tag": f"{r['payload'].get('institution')} · {r['payload'].get('region')}"}
        for r in reversed(_today_rows(store, "official_feeds", day))
        if r["status"] == "OK" and r["payload"].get("headline")][:MAX_ITEMS]
    flows = {}
    for r in _today_rows(store, "institutional_flows", day, hours=24 * 5):
        p = r["payload"]
        if p.get("segment") in ("NSE_EQ|CASH", "NSE_FO|INDEX_FUTURES"):
            flows[(p["session_date"], p["kind"], p["segment"])] = p
    items = []
    for (session, kind, segment), p in sorted(flows.items(), reverse=True):
        if segment == "NSE_EQ|CASH":
            items.append({"time": session, "text": f"{kind} cash net {p.get('net_amount'):+,.0f} cr",
                          "tag": f"buy {p.get('buy_amount'):,.0f} / sell {p.get('sell_amount'):,.0f}"})
        else:
            long_, short = p.get("total_long_contracts") or 0, p.get("total_short_contracts") or 0
            share = long_ / (long_ + short) if long_ + short else None
            items.append({"time": session, "text": f"FII index futures {share:.0%} long" if share is not None
                          else "FII index futures", "tag": f"{long_:,} long / {short:,} short"})
    out["institutional_flows"] = items[:MAX_ITEMS]
    return out


def _epoch(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _quote_outputs(rows):
    """Newest quotes first; rollover/selection/mapping records shown as notes. Status and
    flags are shown so a stale (last-session) price is never mistaken for a live one."""
    items = []
    for r in reversed(rows):
        p = r["payload"]
        if "|Q|" in r["record_id"]:
            name = p.get("label") or (p.get("contract") or {}).get("trading_symbol") or p.get("instrument_key")
            price = p.get("last_price")
            flags = [f for f in r.get("quality_flags", []) if f in ("LAST_SESSION_PRICE_NOT_LIVE",
                                                                    "LAST_TRADE_TIME_IMPLAUSIBLE", "MASTER_STALE")]
            items.append({"time": p.get("last_trade_time") or r["observed_at"],
                          "text": f"{name}: {price:,.2f}" if isinstance(price, (int, float)) else f"{name}: no price",
                          "tag": " · ".join([r["status"]] + flags) + (f" · change {p['net_change']:+.2f}"
                                                                   if isinstance(p.get("net_change"), (int, float)) else "")})
        elif r["record_id"].startswith("rollover|"):
            items.append({"time": r["observed_at"], "text": f"ROLLOVER to {p['to'].get('trading_symbol')}",
                          "tag": "contract change: series not joined"})
        elif r["status"] != "OK":
            items.append({"time": r["observed_at"], "text": "poll failed",
                          "tag": f"{r['status']} · {p.get('error_kind') or p.get('error_type') or p.get('mapping')}"})
        if len(items) >= MAX_ITEMS:
            break
    return items


PHASES = {"BUILDING_REPORT": "predictor", "CHILD_AGENTS": "orchestrator", "DEBATE": "debate",
          "CHALLENGER": "challenger", "NOTIFYING": "notifier"}


def lineage(settings, trading, intel):
    """Master/child graph mirroring the real wiring in app/analysis/shadow_agents.py
    (ShadowMaster.process) and intel/collector.py. Layer = depth in the hierarchy."""
    from app.analysis.shadow_agents import challenger_config
    session = trading["session"]
    online = session["state"] == "ONLINE"
    phase_node = PHASES.get(session.get("phase") or "")
    agents = {a["name"]: a for a in trading["agents"]}
    recovery = session.get("ai_recovery") or {}
    recovery_detail = (f"; calls {recovery.get('calls_today', '?')}/{recovery.get('max_calls_per_day', '?')}"
                       f"; retry {recovery.get('retry_in_seconds', 0)}s; {recovery.get('error_category', 'UNKNOWN')}") if recovery else ""

    # 24 Oct: where the live runtime writes, and whether <project>/data is a mirror.
    from app.config.runtime_paths import check as storage_check
    paths = storage_check(settings.storage)
    storage_state = ("CONFIG PROBLEM" if paths["problems"] else
                     "ON ONEDRIVE" if "DATA_DIR_ON_ONEDRIVE" in paths["warnings"] else "LOCAL")
    storage_role = (f"DATA_DIR {paths['data']} · LOG_DIR {paths['logs']} · research {paths['research']} · "
                    + ("project data/ is a post-session mirror (runtime_mirror.py)" if paths["mirrored"]
                       else "project data/ is the runtime (OneDrive-synced)")
                    + " · slow telemetry writes queue (counted); failed, >2 s or backed-up writes close entries")

    def staged(node_id, enabled=True, blocked=None):
        if not online:
            return session["state"]
        if blocked:
            return blocked
        if not enabled:
            return "DISABLED"
        return "WORKING" if phase_node == node_id else "IDLE"

    _, challenger_problem = challenger_config(settings)
    monitor = session.get("position_monitor") or {}
    safety_state = ("HEALTHY" if monitor.get("healthy") else "DEGRADED") if monitor else "NOT OBSERVED"
    if monitor.get("monitoring") in ("NOT_READY", "STOPPED", "UNRESOLVED"):
        safety_state = monitor["monitoring"].replace("_", " ")       # P0 2026-10-22: no false health
    if (monitor.get("risk_worker_fault") or {}).get("state") == "OPEN":
        safety_state = "FAULTED"                                     # rc-.10: persisted critical fault
    persistence = monitor.get("persistence") or {}
    journal_state = (("EMERGENCY" if persistence.get("emergency") else
                      "HEALTHY" if monitor.get("journal", {}).get("healthy") else "DEGRADED")
                     if monitor else "NOT OBSERVED")
    outbox_state = ("HEALTHY" if monitor.get("outbox", {}).get("healthy") else "DEGRADED") if monitor else "NOT OBSERVED"
    # rc-.9: the engine's published subsystem health, so dashboard and engine agree
    # (an OPEN outbox storage-fault episode shows FAULTED, never HEALTHY).
    subsystems = (session.get("operational_health") or {}).get("subsystems") or {}
    if monitor and subsystems.get("journal"):
        journal_state = subsystems["journal"]["state"]
    if monitor and subsystems.get("outbox"):
        outbox_state = subsystems["outbox"]["state"]
    controls_state = ("PAUSED" if monitor.get("entries_paused") else
                      "BLOCKED" if monitor.get("startup_blocks") else
                      "RECOVERING" if monitor.get("same_day_recovery") == "UNVERIFIED" else
                      "GAP HOLD" if (monitor.get("gap_hold_seconds") or 0) > 0 else "OPEN") if monitor else "NOT OBSERVED"
    # Stabilization 2026-10-22: which paper entry policy is in force, and AI health.
    policy = monitor.get("entry_policy") or "strict"
    outbox_role = ("entry intent HELD durably, released only after the paper position is recorded, withdrawn if refused; "
                   "exit notices held until the close is durable; restart resolves HELD notices against the "
                   "position journal; failed sends retried; delivery health current, not sticky"
                   if policy == "recoverable" else
                   "entry needs an SMTP receipt within 0.5 s; queue acceptance is not email delivery")
    ai_health = recovery.get("health")
    nodes = [
        {"id": "engine", "label": "Trading engine", "role": "paper · 5-min cycle · regular-session levels 09:15–15:30 IST", "layer": 0,
         "state": session["state"], "card": None},
        {"id": "analyst", "label": "Analyst (production AI)", "role": settings.ai.model + " · bounded recovery; diagnostics every 15 min; candidate reviews unthrottled" + recovery_detail, "layer": 1,
         "state": (ai_health or (session.get("ai_recovery") or {}).get("state", "IDLE")) if online else session["state"], "card": None},
        {"id": "heartbeat", "label": "Runtime status writer", "role": "one latest-value worker; lag/failure blocks entries; drains on shutdown", "layer": 1,
         "state": ("HEALTHY" if session.get("heartbeat_writer", {}).get("healthy") else "DEGRADED") if online else session["state"], "card": None},
        {"id": "master", "label": "Shadow Master", "role": "coordinator · observe only", "layer": 1,
         "state": session["state"] if not online else (session.get("pipeline") or "IDLE").replace("REST", "IDLE"),
         "card": None},
        {"id": "predictor", "label": "1 · Predictor", "role": "volatility benchmark", "layer": 2,
         "state": staged("predictor"), "card": "a:predictor"},
        {"id": "orchestrator", "label": "2 · Orchestrator", "role": "runs 8 child agents", "layer": 2,
         "state": staged("orchestrator"), "card": None},
        {"id": "debate", "label": "3 · CALL/PUT debate", "role": "two advocates + rebuttal", "layer": 2,
         "state": staged("debate", settings.shadow_debate_enabled), "card": "a:call_put_debate"},
        {"id": "challenger", "label": "4 · Challenger", "role": settings.shadow_challenger_model, "layer": 2,
         "state": staged("challenger", blocked="NO KEY" if challenger_problem else None),
         "card": "a:challenger"},
        {"id": "notifier", "label": "5 · Notifier", "role": "email on warning/block", "layer": 2,
         "state": staged("notifier"), "card": None},
    ]
    edges = [{"from": "engine", "to": "analyst", "label": "snapshot"},
             {"from": "engine", "to": "heartbeat", "label": "latest status"},
             {"from": "engine", "to": "master", "label": "cycle result"},
             {"from": "analyst", "to": "master", "label": "review"}]
    nodes.extend([
        {"id": "position_risk", "label": "Position risk monitor", "role": "independent 200ms worker; same exits; attempts vs verified stop evaluations tracked apart; restored position unverified until fresh quotes; 2s verified-check gate; "
                                                                                      "an iteration error or a dead worker is a persisted critical fault (<DATA_DIR>/risk_worker_fault.json) that blocks entries until the owner acknowledges it; diagnostics never stop the worker",
         "layer": 1, "state": safety_state if online else session["state"], "card": None},
        {"id": "ordered_journal", "label": "Ordered position journal", "role": "bounded 4096 jobs, 256 reserved for position transitions + ordered overflow; durable only after fsync; unconfirmed blocks entries and CLEAN",
         "layer": 2, "state": journal_state, "card": None},
        {"id": "operator_controls", "label": "Owner entry controls", "role": "<DATA_DIR>/PAUSE_ENTRIES blocks new paper entries, exits unaffected; <DATA_DIR>/position_reconciliation.json acknowledges earlier-day OPEN positions",
         "layer": 1, "state": controls_state if online else session["state"], "card": None},
        {"id": "runtime_storage", "label": "Runtime folder", "role": storage_role, "layer": 3,
         "state": storage_state, "card": None},
        {"id": "alert_outbox", "label": "Durable alert outbox", "role": f"paper entry policy {policy}: {outbox_role}; unknown SMTP outcome requires review; "
                                                                         "a failed write opens a durable storage-fault episode (alert_outbox/storage_fault.state) "
                                                                         "that blocks entries until probe-verified or owner-acknowledged",
         "layer": 2, "state": outbox_state, "card": None},
    ])
    edges.extend([{"from": "engine", "to": "position_risk", "label": "shared position lock; independent fresh ticks"},
                  {"from": "position_risk", "to": "ordered_journal", "label": "ordered transitions (reserved, fsync-confirmed)"},
                  {"from": "ordered_journal", "to": "runtime_storage", "label": "day journal rows (DATA_DIR)"},
                  {"from": "alert_outbox", "to": "runtime_storage", "label": "notice records (DATA_DIR)"},
                  {"from": "operator_controls", "to": "engine", "label": "entry gate only"},
                  {"from": "position_risk", "to": "alert_outbox", "label": "exit intent"},
                  {"from": "engine", "to": "alert_outbox",
                   "label": "entry intent (held until position recorded)" if policy == "recoverable"
                   else "entry and report intent"}])
    # 6 Nov: Market Evidence Layer v1 (app/market_evidence), shadow only.
    evidence_status = session.get("market_evidence") or {}
    evidence_state = (f"SHADOW · {evidence_status.get('written', 0)} written · {evidence_status.get('dropped', 0)} dropped"
                      if online and evidence_status.get("alive") else
                      str(evidence_status.get("mode", settings.market_evidence.effective_mode)).upper() if online
                      else session["state"])
    nodes.append({"id": "market_evidence", "label": "Market evidence (shadow)",
                  "role": "6 Nov v1 · after each cycle's decision is final, an immutable copy goes to its own daemon "
                          "worker (bounded queue, drops counted) · structure, PDH/PDL/OR/swing acceptance-rejection-sweep, "
                          "pivots, EMA context, FVG/IFVG, futures RVOL by clock, approximate order flow from the F3 tick "
                          "file, volatility state, option context · contradictions kept, research score only · "
                          "never read by the engine, AI, risk or alerts; gate interface always NEUTRAL · "
                          "<DATA_DIR>/<day>/market_evidence.jsonl (write-once lines)",
                  "layer": 1, "state": evidence_state, "card": None})
    edges.append({"from": "engine", "to": "market_evidence", "label": "finished cycle copy (non-blocking, after the decision)"})
    edges.append({"from": "market_evidence", "to": "runtime_storage", "label": "market_evidence.jsonl (DATA_DIR)"})
    # 7 Nov: real-order mirror (app/live). PAPER_MODE is the single switch:
    # true = DRY RUN (read-only broker checks, simulated orders), false = real orders.
    live_status = session.get("live_orders") or {}
    mode = "DRY RUN" if settings.live.paper_mode else "LIVE"
    if not online:
        live_state = f"{mode} · {session['state']}"
    else:
        live_state = ("HALTED" if live_status.get("halted") else
                      "DAY DONE" if live_status.get("done") else
                      f"{mode} · {live_status.get('trades', 0)} trades · day P&L {live_status.get('day_pnl', 0)}")
    if settings.live.paper_mode and live_status.get("halted"):
        live_state = "DRY RUN · HALTED"
    nodes.append({"id": "live_orders", "label": "Real-order mirror",
                  "role": "PAPER_MODE=true: DRY RUN - static IP, funds and broker positions read for real, orders "
                          "simulated, nothing sent, no email, <DATA_DIR>/<day>/live_state_dry.json + "
                          "live_orders_dry.jsonl · PAPER_MODE=false: REAL orders · "
                          "own thread; engine hooks only queue · paper entry -> BUY LIMIT at the fresh live ask "
                          "(min(paper lots, LIVE_MAX_LOTS), fits balance and remaining day-loss budget), never above "
                          "the signal ask + LIVE_ENTRY_MAX_SLIPPAGE_PERCENT; repriced up to 2x (broker modify) only "
                          f"when LIVE_ENTRY_REPRICE_ENABLED=true (now {'ON' if settings.live.entry_reprice_enabled else 'OFF'}); "
                          "an unfilled BUY uses no trade (attempts capped at the trade limit + 1); a REAL entry also "
                          f"needs its spend + engine exposure within LIVE_CAPITAL_ALLOCATION "
                          f"(Rs {settings.live.capital_allocation:,.0f}), today's signed pre-open gate PASS and an "
                          "isolated account (fresh broker positions + working orders: nothing manual, unowned or "
                          "unconfirmed; unreadable or slow = skip; nothing cancelled) -> exchange "
                          "SL at the paper stop · paper exit -> saved exit intent, retried until flat (broker holding "
                          "read first, unknown orders found by tag, never more than held, stop restored between tries) · "
                          "live position without its paper position, session stop or failed start -> closed by the engine · "
                          "day loss limit / profit lock end the day · <DATA_DIR>/LIVE_STOP stops new entries · "
                          "restart reconciles with Upstox positions · <DATA_DIR>/<day>/live_state.json + live_orders.jsonl",
                  "layer": 1, "state": live_state, "card": None})
    edges.append({"from": "engine", "to": "live_orders", "label": "paper entry/exit (queued, non-blocking)"})
    # 23 Nov (rc-.47): a paper trade whose real entry was ENTRY_SKIPPED (no order sent) does not count
    # toward the consecutive-loss streak; rejected or unfilled BUYs still count. Read at exit and restart.
    edges.append({"from": "live_orders", "to": "engine",
                  "label": "live_state.json ENTRY_SKIPPED paper ids (no order sent) -> excluded from the "
                           "loss streak; rejected/unfilled BUYs still count (read-only)"})
    # 23 Nov (rc-.47): the blocked-signal what-if in the daily summary reads 1-minute NIFTY bars and
    # recorded option ticks, and reports a first-come one-position-at-a-time total.
    edges.append({"from": "engine", "to": "alert_outbox",
                  "label": "signals + option_chain + candles_1m + quote_observations -> blocked-signal "
                           "what-if (1-min stops, tick prices, sequential total) in the daily summary"})
    # 12 Nov: the end-of-day summary reports the real account apart from paper.
    edges.append({"from": "live_orders", "to": "alert_outbox",
                  "label": "live_state.json -> REAL ACCOUNT section of the daily summary (read-only)"})
    # 13 Nov (rc-.42): persistent pre-open gate; the mirror accepts no real entry without today's PASS.
    nodes.append({"id": "preopen_gate", "label": "Pre-open gate",
                  "role": "Nifty50-PreOpen-Gate, weekdays 08:50 then retries every 15 min to 10:20 (rc-.44; "
                          "Windows task, independent of any editor/assistant session; per-day run lock; a valid "
                          "PASS is never replaced; the early-alerts watcher emails FAIL / did-not-run / recovery) "
                          "· read-only: release integrity, repricing OFF, auth, broker "
                          "flat (no position/working order), order route, funds for 1 ATM lot within "
                          "LIVE_CAPITAL_ALLOCATION, reconciliation · writes a signed <DATA_DIR>/<day>/preopen_gate.json "
                          "(PASS or FAIL) · never sends orders, never touches LIVE_STOP",
                  "layer": 0, "state": "SCHEDULED", "card": None})
    edges.append({"from": "preopen_gate", "to": "live_orders",
                  "label": "signed same-day PASS required before every new real entry (missing/stale/invalid = blocked)"})
    # 9 Nov: engine watchdog (scheduled every minute in market hours).
    nodes.append({"id": "watchdog", "label": "Engine watchdog",
                  "role": "Nifty50-Engine-Watchdog, weekdays 09:06-15:30 every minute · relaunches the 09:05 "
                          "engine task after a crash (run left RUNNING) or a non-zero exit "
                          "(<DATA_DIR>/<day>/engine_exit.json); never while a session lock is held; spaced "
                          "2/4/8/15/30 min, max 6 a day, then closes an open live position · "
                          "<DATA_DIR>/<day>/watchdog.json",
                  "layer": 0, "state": "SCHEDULED", "card": None})
    edges.append({"from": "watchdog", "to": "engine", "label": "relaunch after crash (same task, same .env)",
                  "dashed": True})
    edges.append({"from": "watchdog", "to": "live_orders", "label": "forced close after repeated crashes",
                  "dashed": True})
    # 8 Nov (U4): the mirror reads whether the paper position is still open.
    edges.append({"from": "engine", "to": "live_orders", "label": "paper position open? (orphan close)",
                  "dashed": True})
    edges.append({"from": "live_orders", "to": "runtime_storage", "label": "live_orders.jsonl (DATA_DIR)"})
    for node in ("predictor", "orchestrator", "debate", "challenger", "notifier"):
        edges.append({"from": "master", "to": node})
    for name in dash_agent_names(agents):
        nodes.append({"id": f"agent:{name}", "label": name.replace("_", " "), "role": "child agent",
                      "layer": 3, "state": agents[name]["state"], "card": f"a:{name}"})
        edges.append({"from": "orchestrator", "to": f"agent:{name}"})
    for side in ("CALL", "PUT"):
        nodes.append({"id": f"adv:{side}", "label": f"{side} advocate", "role": "debate child", "layer": 3,
                      "state": staged("debate", settings.shadow_debate_enabled), "card": "a:call_put_debate"})
        edges.append({"from": "debate", "to": f"adv:{side}"})
    edges.append({"from": "debate", "to": "challenger", "label": "arguments", "dashed": True})
    nodes.append({"id": "intel_bridge", "label": "Intel snapshot", "role": "reads stored news + labels; 60s cutoff; shadow only",
                  "layer": 1, "state": "READ ONLY", "card": None})
    for target in ("debate", "challenger"):
        edges.append({"from": "intel_bridge", "to": target, "label": "news evidence", "dashed": True})

    collector_state = intel["collector"]["state"]
    inodes = [{"id": "collector", "label": "Intel collector", "role": "separate process · master",
               "layer": 0, "state": collector_state, "card": None}]
    iedges = []
    try:
        phone_state = json.loads((settings.storage.data_path() / "phone_auth" / "status.json").read_text(encoding="utf-8"))
        phone_phase = phone_state.get("phase", "UNKNOWN")
        phone_label = {"VERIFIED": "LAST CALLBACK VERIFIED", "PENDING": "LAST REQUEST PENDING",
                       "REQUESTING": "REQUEST OUTCOME UNKNOWN", "REQUEST_FAILED": "REQUEST FAILED"}.get(phone_phase, "UNKNOWN")
    except (OSError, ValueError, AttributeError):
        phone_label = "NOT ACTIVATED"
    inodes.append({"id": "phone_auth", "label": "Upstox phone approval",
                   "role": "separate optional receiver; phone approval -> Azure relay (HTTPS, reverse SSH) or ngrok "
                           "-> account verification -> .env token; "
                           "collector reloads on credential change; next engine start reads saved token; "
                           "07:45 task asks only on exchange-calendar session days (Muhurat yes, holidays no) "
                           "and skips when the token still works; last result is not service health",
                   "layer": 0, "state": phone_label, "card": None})
    iedges.append({"from": "phone_auth", "to": "collector", "label": "verified token via .env; mtime recovery", "dashed": True})
    by_name = {s["name"]: s for s in intel["sources"]}
    for name, source in by_name.items():
        layer = 2 if name in ("news_sentiment", "market_news", "official_impact") else 1
        inodes.append({"id": f"src:{name}", "label": source["label"], "role": "child source",
                       "layer": layer, "state": source["state"], "card": f"s:{name}"})
        iedges.append({"from": "collector", "to": f"src:{name}"})
    if "news_sentiment" in by_name and "news_upstox" in by_name:
        iedges.append({"from": "src:news_upstox", "to": "src:news_sentiment",
                       "label": "reads stored news", "dashed": True})
    if "news_sentiment" in by_name and "public_news_feeds" in by_name:
        iedges.append({"from": "src:public_news_feeds", "to": "src:news_sentiment",
                       "label": "headlines", "dashed": True})
    for name in ("news_upstox", "public_news_feeds"):
        if "market_news" in by_name and name in by_name:
            iedges.append({"from": f"src:{name}", "to": "src:market_news",
                           "label": "headlines", "dashed": True})
    if "official_impact" in by_name and "official_feeds" in by_name:
        iedges.append({"from": "src:official_feeds", "to": "src:official_impact",
                       "label": "official headlines (SEBI orders / non-market PIB rule-excluded)", "dashed": True})
    inodes.append({"id": "shadow_export", "label": "Shadow intel bridge", "role": "read by trading diagram's Intel snapshot; not production",
                   "layer": 3, "state": "READ ONLY", "card": None})
    for name in ("news_upstox", "public_news_feeds", "news_sentiment"):
        if name in by_name:
            iedges.append({"from": f"src:{name}", "to": "shadow_export", "dashed": True})
    inodes.append({"id": "features", "label": "Pre-open features", "role": "on demand · descriptive",
                   "layer": 3, "state": "ON DEMAND", "card": None})
    for name in ("calendar", "news_upstox", "news_sentiment", "public_news_feeds"):
        if name in by_name:
            iedges.append({"from": f"src:{name}", "to": "features", "dashed": True})
    inodes.append({"id": "morning_brief", "label": "Morning brief (email)",
                   "role": "09:00 weekdays · stored intel + previous session records + F3 ticks · report only, untested "
                           "lean-v2.1 (rejected DW1/DW4 cues shown, never voted; future/weekend/inconsistent quote times "
                           "and non-LIVE Asia never vote) · DATA STATUS (AUTH_REQUIRED/SOURCES_DOWN/STALE/UNAVAILABLE) "
                           "kept apart from the lean · no gap call from missing GIFT · write-once cohort ledger "
                           "(ledger_lean_v2.csv, no outcomes; track record blind until the 30-session evaluation)",
                   "layer": 3, "state": "SCHEDULED 09:00", "card": None})
    for name in ("global_indices", "mcx_crude", "calendar", "market_news", "institutional_flows"):
        if name in by_name:
            iedges.append({"from": f"src:{name}", "to": "morning_brief", "dashed": True})
    iedges.append({"from": "collector", "to": "morning_brief", "label": "source health (status file)", "dashed": True})
    inodes.append({"id": "early_alerts", "label": "Watcher: alerts + ops coordinator",
                   "role": "weekdays 09:10-evening (pre-open gate alerts from 08:51: reads <DATA_DIR>/<day>/"
                           "preopen_gate.json, emails FAIL / did-not-run / recovery until 10:45, rc-.44) · gap vs brief, global/news/VIX shocks, TREND DAY (TD-v0, failed T1 as predictor; "
                           "engine 5m candles), ORDER TICKETS sized from the "
                           "real balance (never sent); current-time quote validation, protective stop and fee-inclusive sizing; "
                           "preview only, not execution approval · FII/DII · 09:47 forward-test call (after a complete-rows copy of "
                           "its two inputs when DATA_DIR is local) · post-session runtime mirror, postmortem/scores/"
                           "order-flow/day-walk · restarts a stale collector · blocks idle sleep 07:00-16:30 weekdays, "
                           "emails when the laptop slept in market hours, retries failed emails · ENGINE BLIND alerts (status "
                           "stale, AI unavailable, storage unhealthy, alert outbox faulted, risk worker dead/faulted) · CRITICAL outbox storage-fault "
                           "and risk-worker fault alerts (risk_worker_fault.json) read directly, "
                           "alert from alert_outbox/storage_fault.state read directly, sent by its own notifier · "
                           "LOW MEMORY alert weekdays 08:30-15:30 (free RAM below 1 GB / 500 MB for 2 min; largest "
                           "applications by name; report only) · "
                           "PRE-MARKET token/collector check 07:30-09:05 "
                           "(passive, status file only) · VX1-F forward log step 10:20-14:14 + post-session index "
                           "download STAGED (never replaces history files) and VX1-F outcome binding (blind; skipped if "
                           "the download failed) · post-session learning loop and strategy factory (report only) · post-session "
                           "email reports session close finality (safety marker + strict evidence, read only) · post-session "
                           "thesis-desk scorecard (report only) · post-session market-evidence outcome labels and "
                           "daily report (report only) · long-running; "
                           "Nifty50-Background-Services starts it (and the collector, dashboard) at logon and weekdays 06:50",
                   "layer": 3, "state": "AUTO START", "card": None})
    iedges.append({"from": "morning_brief", "to": "early_alerts", "label": "implied open", "dashed": True})
    iedges.append({"from": "early_alerts", "to": "collector", "label": "supervises (restart if stale)", "dashed": True})
    for name in ("global_indices", "market_news", "institutional_flows"):
        if name in by_name:
            iedges.append({"from": f"src:{name}", "to": "early_alerts", "dashed": True})
    research_nodes = [
        {"id": "session_learning", "label": "Daily session research", "role": "bounded post-close fixed-rule tests; finality and data quarantine; costs and no-trade baseline; findings for review, no promotion", "layer": 1,
         "state": session_learning_status().get('state', 'NOT RUN'), "card": None},
        # 30 Oct: unified decision record (scripts/thesis_desk.py), shadow only.
        {"id": "thesis_desk", "label": "Thesis desk (decision record)",
         "role": "shadow only, paper index points · each engine cycle: code builds an as-of evidence packet "
                 "(structure, options economics, base rates; FULL arm adds global/calendar, futures order flow "
                 "(unvalidated), news) -> AI writes thesis/trigger/invalidation/expiry -> code checks triggers on "
                 "closed bars, rejects direction flips until invalidation fires, fixed limits (3 entries, "
                 "09:30-14:30, (reward-9)>=1.5x risk); PRICE_ONLY arm for comparison; own AI budget; "
                 "nightly scorecard vs engine and no trade; never reaches engine, risk, notifier or broker",
         "layer": 1, "state": thesis_desk_status(), "card": None},
        {"id": "recorded_sessions", "label": "Closed session records", "role": "local candles and prior-session VIX; explicit date cutoff; no future-session reads", "layer": 0,
         "state": "READ ONLY", "card": None},
        {"id": "recent_research", "label": "Recent-session research", "role": "frozen S1/S11/S12; gap quarantine; exploratory index points; no automatic promotion", "layer": 1,
         "state": recent_research_status().get('state', 'NOT RUN'), "card": None},
        {"id": "claude_desk", "label": "Claude paper desk", "role": "external agent; separate index ledger; no production orders", "layer": 0,
         "state": "EXTERNAL OWNER", "card": None},
        {"id": "desk_guard", "label": "Desk state check", "role": "ledger + closed bars; stop/target touch review, stale-data rejection and overlapping-entry guard", "layer": 1,
         "state": "ON REPORT / ENTRY", "card": None},
        {"id": "desk_report", "label": "Desk report sender", "role": "reconciliation must pass; state footer; no inferred option fills", "layer": 2,
         "state": "ON DEMAND", "card": None},
        {"id": "daily_evidence", "label": "Daily evidence report", "role": "persistent jobs, max 3 attempts; manual/scheduled exits -> run finality + immutable forecasts -> scorecards; no rule changes",
         "layer": 0, "state": "ON SUCCESSFUL SESSION EXIT", "card": None},
        {"id": "research_lab", "label": "Research lab", "role": "bounded offline orchestrator · no live actions",
         "layer": 0, "state": "MANUAL · NOT SCHEDULED", "card": None},
        {"id": "research_director", "label": "Research Director", "role": "budget, priorities, stop rules",
         "layer": 1, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "market_researcher", "label": "Market Researcher", "role": "data and economic context; timestamp-valid evidence only",
         "layer": 2, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "strategy_inventor", "label": "Strategy Inventor", "role": "preregister falsifiable rules",
         "layer": 2, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "red_team_critic", "label": "Red-Team Critic", "role": "adversarial review",
         "layer": 2, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "quant_backtester", "label": "Quant Backtester", "role": "existing S11/S12 index signal evaluators; option execution not run",
         "layer": 2, "state": "S11/S12 EXPOSED IS", "card": None},
        {"id": "options_microstructure_reviewer", "label": "Options Microstructure", "role": "quotes, spreads, liquidity and fill evidence",
         "layer": 2, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "statistical_auditor", "label": "Statistical Auditor", "role": "fail-closed evidence gates",
         "layer": 2, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "portfolio_risk_reviewer", "label": "Portfolio Risk Reviewer", "role": "exposure and risk aggregation; no production controls",
         "layer": 2, "state": "CONFIGURED · MANUAL", "card": None},
        {"id": "experiment_registry", "label": "CSV registry + artifacts", "role": "immutable IDs; bounded attempts",
         "layer": 3, "state": "IMPLEMENTED", "card": None},
        {"id": "promotion_gate", "label": "Human promotion gate", "role": "no automatic baseline changes",
         "layer": 3, "state": "REQUIRED", "card": None},
        {"id": "decision_research", "label": "Decision research (as-of)",
         "role": "research/decision: as-of snapshots from decision_inputs, live-quote cost hurdle, DecisionProposal "
                 "(NO_TRADE default), candidate register, data-quality audit; offline, never in the entry path",
         "layer": 1, "state": "MANUAL · OFFLINE", "card": None},
        {"id": "vx1_forward", "label": "VX1-F forward log",
         "role": "owner-approved 2026-10-20 · impl-2 (Codex audit) · real-time RV/IV tercile forecasts from the "
                 "engine's recorded cycles (written by the watcher, exclusive write-once per slot, never back-filled, "
                 "only under the frozen manifest) · bound to write-once official-bar outcome snapshots without "
                 "computing outcomes; verdict only after 20 eligible sessions and a named release; observational, "
                 "never read by the engine, AI, alerts or brief",
         "layer": 1, "state": "FORWARD LOGGING", "card": None},
        {"id": "official_history", "label": "Official history store",
         "role": "C:/NiftyData/history · existing files never replaced by jobs (CM10) · post-session downloads "
                 "go to history/staging (immutable, hashed) · owner-run --publish-append-only extends a month "
                 "only append-only, old bytes versioned",
         "layer": 0, "state": "PROTECTED", "card": None},
        {"id": "learning_loop", "label": "Learning loop (nightly)",
         "role": "28 Oct · watcher post-session job · skip-rules learned only from earlier trades (in-sample "
                 "backtest ledger + closed paper trades), judged walk-forward by month and forward on later paper "
                 "trades (rule created before the trade opened, by timestamp) · 30 Oct: paper trades only from "
                 "eligible sessions (protocol start 8 Oct, session-monitor finality, strict evidence not failed, "
                 "opening signal row), exclusions reported · 5 Nov eligibility v2: each trade verified against "
                 "its own closed journal record and P&L; a session is excluded only before the protocol, with a "
                 "journal position open at its end or unresolved exposure; session faults are listed as admitted "
                 "and the strict v1 result is reported beside it · PROMOTE_READY needs both positive with "
                 "CI above zero · report only, never changes engine rules · research/reports/learning",
         "layer": 1, "state": "NIGHTLY · REPORT ONLY", "card": None},
        {"id": "strategy_factory", "label": "Strategy factory (nightly)",
         "role": "28 Oct · watcher post-session job · the configured AI model invents strategy specs in a fixed "
                 "language (as-of features, option vehicle, stop/target/time exits; seeded grammar if AI fails), "
                 "told in-sample results only · critic rejects invalid, duplicate and over-tried families · "
                 "in-sample test on real expired option prints, pass bar alpha spending 0.05*6/(pi^2 k^2) "
                 "(total at most 0.05; 30 Oct) · locked window run once, reserved durably before it runs "
                 "· FORWARD_PENDING survivors · report only · research/reports/factory · 29 Oct: Codex adds a "
                 "second batch of ideas from the same brief · 11 Nov: PAUSED by owner decision (marker "
                 "research/reports/factory/PAUSED.json): no new candidates, registry kept; delete it to resume",
         "layer": 1, "state": "PAUSED · REPORT ONLY", "card": None},
        {"id": "market_evidence_eval", "label": "Market evidence evaluation",
         "role": "6 Nov · watcher post-session job research.market_evidence_outcomes: forward labels in a SEPARATE "
                 "write-once file (spot/futures 5-60m, MFE/MAE, paper trades joined) + daily report · "
                 "research.market_evidence_eval: groups A-D, single features, frozen ablation; verdict once after "
                 ">= 30 forward sessions; replayed 13 Oct-5 Nov sessions are a development sample, never evidence · "
                 "report only",
         "layer": 1, "state": "NIGHTLY · REPORT ONLY", "card": None},
        {"id": "codex_cli", "label": "Codex (read-only)",
         "role": "29 Oct · research/codex_bridge: Codex CLI, read-only sandbox, ephemeral, no inherited shell "
                 "environment · second strategy inventor in the nightly factory (in-sample results only) · "
                 "release reviewer before deploy (scripts/codex_review.py, advisory) · research critic "
                 "(research/codex_critic.py, advisory) · never edits files or touches the engine",
         "layer": 2, "state": "NIGHTLY + MANUAL · ADVISORY", "card": None},
    ]
    research_edges = [
        {"from": "official_history", "to": "strategy_factory", "label": "index, VIX and expired option prints"},
        {"from": "strategy_factory", "to": "promotion_gate", "label": "FORWARD_PENDING only; owner release applies"},
        {"from": "codex_cli", "to": "strategy_factory", "label": "second batch of strategy specs"},
        {"from": "codex_cli", "to": "promotion_gate", "label": "release reviews + research critiques (advisory)",
         "dashed": True},
        {"from": "recorded_sessions", "to": "learning_loop",
         "label": "closed paper trades + entry signals + position journals + safety markers + run manifests "
                  "(eligibility)"},
        {"from": "daily_evidence", "to": "learning_loop", "label": "strict evidence state (strict v1 comparison only)",
         "dashed": True},
        {"from": "official_history", "to": "learning_loop", "label": "in-sample backtest ledger (OOS never read)"},
        {"from": "learning_loop", "to": "promotion_gate", "label": "PROMOTE_READY only; owner release applies"},
        {"from": "recorded_sessions", "to": "market_evidence_eval",
         "label": "market_evidence.jsonl + 5m candles + order-flow bars + paper trades (after the session)"},
        {"from": "market_evidence_eval", "to": "research_director", "label": "daily report; verdict after 30 sessions",
         "dashed": True},
        {"from": "recorded_sessions", "to": "vx1_forward", "label": "live decision inputs (as-of)"},
        {"from": "official_history", "to": "vx1_forward", "label": "staged official bars -> outcome snapshot"},
        {"from": "vx1_forward", "to": "research_director", "label": "verdict after 20 sessions", "dashed": True},
        {"from": "recorded_sessions", "to": "recent_research", "label": "bounded offline input"},
        {"from": "recorded_sessions", "to": "decision_research", "label": "recorded cycles, chains, journals"},
        {"from": "decision_research", "to": "research_director", "label": "proposals + cost/quality audits", "dashed": True},
        {"from": "recent_research", "to": "research_director", "label": "results for review", "dashed": True},
        {"from": "claude_desk", "to": "desk_guard", "label": "ledger + candles"},
        {"from": "desk_guard", "to": "desk_report", "label": "validated state"},
        {"from": "daily_evidence", "to": "research_director", "label": "evidence for manual review", "dashed": True},
        {"from": "recorded_sessions", "to": "session_learning", "label": "closed-session cutoff; read only"},
        {"from": "recorded_sessions", "to": "thesis_desk", "label": "live cycle files + intel records (as-of, read only)"},
        {"from": "thesis_desk", "to": "research_director", "label": "nightly scorecard; verdict after 20 sessions",
         "dashed": True},
        {"from": "session_learning", "to": "research_director", "label": "quarantines + tested benchmarks + proposals", "dashed": True},
        {"from": "research_lab", "to": "research_director"},
        {"from": "research_director", "to": "market_researcher"},
        {"from": "research_director", "to": "strategy_inventor"},
        {"from": "research_director", "to": "red_team_critic"},
        {"from": "research_director", "to": "quant_backtester"},
        {"from": "research_director", "to": "options_microstructure_reviewer"},
        {"from": "research_director", "to": "statistical_auditor"},
        {"from": "research_director", "to": "portfolio_risk_reviewer"},
        {"from": "market_researcher", "to": "strategy_inventor", "label": "evidence brief", "dashed": True},
        {"from": "options_microstructure_reviewer", "to": "statistical_auditor", "label": "execution limitations", "dashed": True},
        {"from": "portfolio_risk_reviewer", "to": "statistical_auditor", "label": "exposure objections", "dashed": True},
        {"from": "strategy_inventor", "to": "experiment_registry", "label": "versioned hypothesis", "dashed": True},
        {"from": "quant_backtester", "to": "statistical_auditor", "label": "results", "dashed": True},
        {"from": "red_team_critic", "to": "statistical_auditor", "label": "objections", "dashed": True},
        {"from": "statistical_auditor", "to": "experiment_registry", "label": "verdict", "dashed": True},
        {"from": "experiment_registry", "to": "promotion_gate", "label": "candidate only", "dashed": True},
    ]
    return {"trading": {"nodes": nodes, "edges": edges},
            "intel": {"nodes": inodes, "edges": iedges},
            "research": {"nodes": research_nodes, "edges": research_edges},
            "isolation": "Research is a separate offline pipeline. It reads registered data/evaluators; only a human can promote. Read-only news context feeds shadow debate/challenger; production decisions and S3 remain isolated."}


def dash_agent_names(agents):
    return [n for n in watch.AGENT_INPUTS if n in agents]


def build_state(settings, task_cache):
    now = datetime.now(IST)
    trading, intel = trading_section(settings, now, task_cache), intel_section(now)
    research = research_section()
    return {"generated_at": now.isoformat(), "trading": trading, "intel": intel,
            "research": research,
            "lineage": lineage(settings, trading, intel)}


def recent_research_status():
    try:
        raw = json.loads((ROOT / 'research' / 'recent_sessions_status.json').read_text(encoding='utf-8'))
        return {**{k: raw.get(k) for k in ('state', 'through', 'run_id', 'artifact', 'error')},
                'families': [{k: f.get(k) for k in ('family', 'decision', 'summary')} for f in raw.get('families', [])]}
    except (OSError, ValueError, TypeError, AttributeError):
        return {'state': 'NOT RUN', 'families': []}


def thesis_desk_status():
    try:
        totals = json.loads((ROOT / "research/reports/thesis_desk/cumulative.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "SHADOW · NOT SCORED YET"
    return f"SHADOW · {totals.get('paired_sessions', 0)} PAIRED SESSION(S) SCORED"


def session_learning_status():
    from research.session_learning import status
    return status(ROOT / 'research/reports/session_learning')


def research_section():
    """Inventory local research artifacts; no backtest or scheduler is started."""
    from research.lab.registry import RegistryError, read_records

    root = ROOT / "research"
    registry = root / "experiments" / "registry.csv"
    tournament_registry = root / "experiments" / "registry_checkpoint_c.csv"
    status_path = root / "tournament_status.json"
    try:
        records = read_records(registry)
    except (OSError, RegistryError):
        records = []
    latest = records[-1] if records else {}
    try:
        recent_records = read_records(root / 'experiments' / 'registry_recent.csv')
    except (OSError, RegistryError):
        recent_records = []
    if recent_records:
        records += recent_records
        latest = max(records, key=lambda r: r.get('timestamp', ''))
    try:
        tournament_records = read_records(tournament_registry)
    except (OSError, RegistryError):
        tournament_records = []
    status = watch._read_json(status_path) or {}
    implemented = {"TC-A-RETEST": "Opening-range breakout and retest",
                   "TC-C-REVERSAL": "Failed-breakout reversal"}
    families = []
    for family_id, label in implemented.items():
        rows = [row for row in tournament_records if row.get("strategy_id") == family_id]
        latest_family = rows[-1] if rows else {}
        state = ("FAILED" if status.get("failed_family") == family_id else
             "RUNNING" if status.get("status") == "RUNNING" and status.get("current_family") == family_id else
             "COMPLETE" if latest_family else "CONFIGURED")
        families.append({"strategy_id": family_id, "label": label, "version": latest_family.get("strategy_version") or "round4-fixed-rule",
                         "state": state, "experiment_count": len(rows),
                         "decision": latest_family.get("decision"),
                         "rejection_reasons": json.loads(latest_family.get("statistical_findings") or "[]"),
                         "evidence_quality": "EXPLORATORY · PREVIOUSLY EXPOSED" if rows else "NOT EVALUATED"})
    for family_id, label in (("TC-B-PULLBACK", "Trend pullback and continuation"),
                             ("TC-D-MEANREVERT", "Regime-filtered mean reversion")):
        families.append({"strategy_id": family_id, "label": label, "version": "NOT IMPLEMENTED",
                         "state": "UNVERIFIED", "experiment_count": 0,
                         "decision": None, "rejection_reasons": ["No tournament evaluator selected."],
                         "evidence_quality": "NO RESULT"})
    run_state = status.get("status", "CONFIGURED")
    from research.evidence_jobs import status as evidence_status
    return {
        "daily_evidence": evidence_status(root / "reports" / "daily"),
        "recent_sessions": recent_research_status(),
        "session_learning": session_learning_status(),
        # 30 Oct (review R6): the lab itself is manual; session research, the learning loop
        # and the strategy factory run nightly after the close (report only).
        "state": "LAB MANUAL · SESSION RESEARCH, LEARNING, FACTORY NIGHTLY",
        "registry_count": len(records),
        "latest_decision": latest.get("decision"),
        "latest_experiment": latest.get("experiment_id"),
        "backtest_adapter": "S11/S12 INDEX SIGNALS ONLY · OPTION EXECUTION NOT RUN",
        "profiles": ["Research Director", "Market Researcher", "Strategy Inventor", "Red-Team Critic",
                     "Quant Backtester", "Options Microstructure Reviewer", "Statistical Auditor",
                     "Portfolio Risk Reviewer"],
        "tournament": {"state": run_state, "experiment_count": len(tournament_records),
                       "completed": sum(1 for row in tournament_records if "DECISION" in row.get("state_history", "")),
                       "failed": int(run_state == "FAILED"),
                       "families": families,
                       "agent_independence": "Logical custom-agent roles; profile multiplicity does not establish independent LLM models.",
                       "options_performance": "UNVERIFIED; index points are not option P&L.",
                       "last_run": status.get("tournament_id")},
        "activation": "Offline manual research only; no unattended schedule, live collection, order, or promotion action.",
    }


# ---------------------------------------------------------------------- web
PAGE = (ROOT / "scripts" / "agent_dashboard.html")


def make_handler(settings, background=True):
    # The scheduled-task lookup runs schtasks.exe (up to 8 s). It used to run inside an
    # /api/state request once a minute, which made that refresh hang (15 Oct). A daemon
    # thread now refreshes it every 30 s; requests only read the cached value.
    task_cache = {"info": {"state": "CHECKING", "next_run": "CHECKING"}, "at": time.monotonic()}
    if background:
        def refresh_tasks():
            while True:
                try:
                    task_cache.update(info=watch.task_schedule(), at=time.monotonic())
                except Exception:
                    pass
                time.sleep(30)
        threading.Thread(target=refresh_tasks, name="task-schedule", daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, kind):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                try:
                    body = json.dumps(build_state(settings, task_cache), default=str).encode()
                    self._send(200, body, "application/json")
                except Exception as error:          # never crash the page; show the error type only
                    self._send(500, json.dumps({"error": type(error).__name__}).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def log_message(self, *args):               # keep the terminal quiet
            pass

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(load_settings()))
    print(f"Agent dashboard (read-only): http://127.0.0.1:{args.port}   Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
