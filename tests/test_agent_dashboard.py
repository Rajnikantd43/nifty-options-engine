"""Agent dashboard: localhost-only, read-only, robust to missing data.

The handler is exercised directly (no sockets): project tests never open network connections.
"""

import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import agent_dashboard as dash  # noqa: E402
from app.config.settings import load_settings  # noqa: E402


def call(path, monkeypatch):
    monkeypatch.setattr(dash, "build_state", lambda settings, cache: {"ok": True})
    handler_cls = dash.make_handler(load_settings(), background=False)
    handler = object.__new__(handler_cls)
    handler.path, handler.request_version, handler.wfile = path, "HTTP/1.1", io.BytesIO()
    handler.requestline, handler.command, handler.client_address = f"GET {path}", "GET", ("127.0.0.1", 0)
    handler.do_GET()
    head, _, body = handler.wfile.getvalue().partition(b"\r\n\r\n")
    return int(head.split()[1]), body


def test_serves_page_and_state(monkeypatch):
    status, body = call("/", monkeypatch)
    assert status == 200 and b"Agent Monitor" in body
    status, body = call("/api/state", monkeypatch)
    assert status == 200 and json.loads(body) == {"ok": True}


def test_unknown_paths_are_refused(monkeypatch):
    for path in ("/../.env", "/data/runtime_status.json", "/api/stop"):
        assert call(path, monkeypatch)[0] == 404


def test_handler_has_no_write_methods():
    handler_cls = dash.make_handler(load_settings(), background=False)
    assert not any(hasattr(handler_cls, m) for m in ("do_POST", "do_PUT", "do_DELETE", "do_PATCH"))


def test_binds_to_localhost_only():
    source = (ROOT / "scripts" / "agent_dashboard.py").read_text(encoding="utf-8")
    assert '("127.0.0.1", args.port)' in source and "0.0.0.0" not in source


def test_state_builds_from_real_files_without_network():
    state = dash.build_state(load_settings(), {"info": {"state": "X", "next_run": "Y"}, "at": 10**12})
    assert state["trading"]["session"]["state"] in ("ONLINE", "CLOSED", "OFFLINE")
    assert {a["name"] for a in state["trading"]["agents"]} >= set(dash.watch.AGENT_INPUTS)
    assert isinstance(state["intel"]["sources"], list)
    assert state["research"]["state"] == "LAB MANUAL · SESSION RESEARCH, LEARNING, FACTORY NIGHTLY"
    assert "state" in state["research"]["session_learning"]
    assert state["research"]["backtest_adapter"].startswith("S11/S12 INDEX SIGNALS ONLY")
    assert state["research"]["tournament"]["options_performance"].startswith("UNVERIFIED")
    assert set(state["research"]["profiles"]) >= {
        "Market Researcher", "Options Microstructure Reviewer", "Portfolio Risk Reviewer"}


def test_clean_shutdown_is_closed_but_a_stale_running_heartbeat_is_offline(monkeypatch):
    from datetime import datetime, timedelta
    old = (datetime.now(dash.IST) - timedelta(hours=2)).isoformat()
    cache = {"info": {"state": "X", "next_run": "Y"}, "at": 10**12}
    recent = (datetime.now(dash.IST) - timedelta(seconds=90)).isoformat()
    monkeypatch.setattr(dash.watch, "load_latest", lambda _p: ({"timestamp": recent, "running": True}, None, None))
    assert dash.trading_section(load_settings(), datetime.now(dash.IST), cache)["session"]["state"] == "STALLED"
    for running, expected in ((False, "CLOSED"), (True, "OFFLINE")):
        monkeypatch.setattr(dash.watch, "load_latest",
                            lambda _p, r=running: ({"timestamp": old, "running": r}, None, None))
        trading = dash.trading_section(load_settings(), datetime.now(dash.IST), cache)
        assert trading["session"]["state"] == expected
        assert {a["state"] for a in trading["agents"]} == {expected}
    monkeypatch.setattr(dash.watch, "load_latest", lambda _p: ({}, None, None))
    assert dash.trading_section(load_settings(), datetime.now(dash.IST), cache)["session"]["state"] == "OFFLINE"


def test_lineage_mirrors_the_real_master_child_wiring():
    from app.analysis.shadow_agents import ShadowAgentOrchestrator
    state = dash.build_state(load_settings(), {"info": {"state": "X", "next_run": "Y"}, "at": 10**12})
    trading, intel, research = (state["lineage"]["trading"], state["lineage"]["intel"],
                                state["lineage"]["research"])
    children = {e["to"] for e in trading["edges"] if e["from"] == "orchestrator"}
    assert children == {f"agent:{a.name}" for a in ShadowAgentOrchestrator().agents}
    stages = [e["to"] for e in trading["edges"] if e["from"] == "master"]
    assert stages == ["predictor", "orchestrator", "debate", "challenger", "notifier"]
    trading_ids = {n["id"] for n in trading["nodes"]}
    intel_ids = {n["id"] for n in intel["nodes"]}
    assert not trading_ids & intel_ids                              # two separate trees
    assert all(e["from"] in intel_ids and e["to"] in intel_ids for e in intel["edges"])
    assert "morning_brief" in intel_ids
    assert "phone_auth" in intel_ids
    phone = next(n for n in intel["nodes"] if n["id"] == "phone_auth")
    assert "last result is not service health" in phone["role"]
    assert "Azure relay" in phone["role"]
    assert any(e["from"] == "phone_auth" and e["to"] == "collector" for e in intel["edges"])
    assert "regular-session levels" in next(n for n in trading["nodes"] if n["id"] == "engine")["role"]
    assert any(e['from'] == 'engine' and e['to'] == 'heartbeat' for e in trading['edges'])
    assert 'bounded recovery' in next(n for n in trading['nodes'] if n['id'] == 'analyst')['role']
    assert any(e['from'] == 'desk_guard' and e['to'] == 'desk_report' for e in research['edges'])
    assert any(e['from'] == 'recorded_sessions' and e['to'] == 'recent_research' for e in research['edges'])
    ticket_role = next(n for n in intel["nodes"] if n["id"] == "early_alerts")["role"]
    assert "current-time quote validation" in ticket_role and "fee-inclusive sizing" in ticket_role
    assert "TREND DAY (TD-v0, failed T1" in ticket_role
    assert "blocks idle sleep 07:00-16:30" in ticket_role
    watcher_node = next(n for n in intel["nodes"] if n["id"] == "early_alerts")
    assert watcher_node["state"] == "AUTO START" and "Nifty50-Background-Services" in ticket_role
    assert "ENGINE BLIND alerts" in ticket_role
    assert "PRE-MARKET token/collector check" in ticket_role and "VX1-F forward log step" in ticket_role
    assert "LOW MEMORY alert weekdays 08:30-15:30" in ticket_role          # 27 Oct memory pressure
    assert "post-session learning loop and strategy factory (report only)" in ticket_role   # 28 Oct
    assert "session close finality" in ticket_role                                         # 30 Oct R7
    factory = next(n for n in research["nodes"] if n["id"] == "strategy_factory")
    assert "fixed language" in factory["role"] and "alpha spending" in factory["role"]      # 30 Oct R4
    assert "reserved durably" in factory["role"]                                            # 30 Oct R3
    assert factory["state"].startswith("PAUSED") and "PAUSED.json" in factory["role"]       # 11 Nov owner pause
    assert {("official_history", "strategy_factory"), ("strategy_factory", "promotion_gate")} <= {
        (e["from"], e["to"]) for e in research["edges"]}
    codex = next(n for n in research["nodes"] if n["id"] == "codex_cli")                   # 29 Oct
    assert "read-only sandbox" in codex["role"] and "never edits files" in codex["role"]
    assert {("codex_cli", "strategy_factory"), ("codex_cli", "promotion_gate")} <= {
        (e["from"], e["to"]) for e in research["edges"]}
    learning = next(n for n in research["nodes"] if n["id"] == "learning_loop")
    assert "never changes engine rules" in learning["role"] and "walk-forward" in learning["role"]
    assert "eligible sessions" in learning["role"] and "by timestamp" in learning["role"]   # 30 Oct R1/R2
    assert ("daily_evidence", "learning_loop") in {(e["from"], e["to"]) for e in research["edges"]}
    assert "eligibility v2" in learning["role"] and "own closed journal record" in learning["role"]   # 5 Nov
    learning_inputs = {e["label"] for e in research["edges"] if e["to"] == "learning_loop"}
    assert any("position journals" in label and "safety markers" in label for label in learning_inputs)
    assert "strict evidence state (strict v1 comparison only)" in learning_inputs
    session = next(n for n in research["nodes"] if n["id"] == "session_learning")          # 30 Oct R6
    assert {("recorded_sessions", "session_learning"), ("session_learning", "research_director")} <= {
        (e["from"], e["to"]) for e in research["edges"]}
    assert session["state"]
    desk = next(n for n in research["nodes"] if n["id"] == "thesis_desk")                  # 30 Oct thesis desk
    assert "shadow only" in desk["role"] and "rejects direction flips" in desk["role"]
    assert "PRICE_ONLY" in desk["role"] and desk["state"].startswith("SHADOW")
    assert {("recorded_sessions", "thesis_desk"), ("thesis_desk", "research_director")} <= {
        (e["from"], e["to"]) for e in research["edges"]}
    assert {("recorded_sessions", "learning_loop"), ("official_history", "learning_loop"),
            ("learning_loop", "promotion_gate")} <= {(e["from"], e["to"]) for e in research["edges"]}
    evidence = next(n for n in trading["nodes"] if n["id"] == "market_evidence")           # 6 Nov MEV1
    assert "never read by the engine" in evidence["role"] and "always NEUTRAL" in evidence["role"]
    assert {("engine", "market_evidence"), ("market_evidence", "runtime_storage")} <= {
        (e["from"], e["to"]) for e in trading["edges"]}
    evaluation = next(n for n in research["nodes"] if n["id"] == "market_evidence_eval")
    assert "SEPARATE" in evaluation["role"] and "development sample, never evidence" in evaluation["role"]
    assert {("recorded_sessions", "market_evidence_eval"), ("market_evidence_eval", "research_director")} <= {
        (e["from"], e["to"]) for e in research["edges"]}
    assert "market-evidence outcome labels" in ticket_role
    brief_role = next(n for n in intel["nodes"] if n["id"] == "morning_brief")["role"]
    assert "lean-v2" in brief_role and "DATA STATUS" in brief_role
    assert any(e["from"] == "collector" and e["to"] == "morning_brief" for e in intel["edges"])
    vx1 = next(n for n in research["nodes"] if n["id"] == "vx1_forward")
    assert vx1["state"] == "FORWARD LOGGING" and "never read by the engine" in vx1["role"]
    assert any(e["from"] == "recorded_sessions" and e["to"] == "vx1_forward" for e in research["edges"])
    # CM10 (2026-10-21): outcomes come from staged official bars; history files are protected.
    history = next(n for n in research["nodes"] if n["id"] == "official_history")
    assert history["state"] == "PROTECTED" and "never replaced" in history["role"]
    assert any(e["from"] == "official_history" and e["to"] == "vx1_forward" for e in research["edges"])
    assert "blind" in brief_role and "cohort ledger" in brief_role
    decision = next(n for n in research["nodes"] if n["id"] == "decision_research")
    assert "never in the entry path" in decision["role"] and decision["state"] == "MANUAL · OFFLINE"
    assert any(e["from"] == "recorded_sessions" and e["to"] == "decision_research" for e in research["edges"])
    research_ids = {n["id"] for n in research["nodes"]}
    assert {"research_lab", "research_director", "market_researcher", "strategy_inventor", "red_team_critic",
            "quant_backtester", "options_microstructure_reviewer", "statistical_auditor",
            "portfolio_risk_reviewer", "experiment_registry", "promotion_gate"} <= research_ids
    assert not (trading_ids | intel_ids) & research_ids
    assert all(e["from"] in research_ids and e["to"] in research_ids for e in research["edges"])
    assert next(n for n in research["nodes"] if n["id"] == "quant_backtester")["state"] == "S11/S12 EXPOSED IS"


def test_ai_cooldown_and_writer_degradation_are_visible():
    trading = {'session': {'state': 'ONLINE', 'ai_recovery': {'state': 'COOLDOWN', 'calls_today': 3,
                'max_calls_per_day': 80, 'retry_in_seconds': 60, 'error_category': 'RATE_LIMIT'},
                'heartbeat_writer': {'healthy': False}}, 'agents': []}
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['analyst']['state'] == 'COOLDOWN'
    assert 'retry 60s' in nodes['analyst']['role'] and 'calls 3/80' in nodes['analyst']['role']
    assert nodes['heartbeat']['state'] == 'DEGRADED'
    assert nodes['position_risk']['state'] == 'NOT OBSERVED'
    assert nodes['alert_outbox']['state'] == 'NOT OBSERVED'
    trading['session']['position_monitor'] = {'healthy': False, 'journal': {'healthy': False},
                                              'outbox': {'healthy': True}}
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['position_risk']['state'] == nodes['ordered_journal']['state'] == 'DEGRADED'
    assert nodes['alert_outbox']['state'] == 'HEALTHY'
    assert any(e['from'] == 'position_risk' and e['to'] == 'ordered_journal'
               for e in graph['trading']['edges'])


def test_position_safety_p0_states_are_visible_in_lineage():
    """P0 2026-10-22: no false monitoring health; persistence emergency; owner entry controls."""
    trading = {'session': {'state': 'ONLINE', 'position_monitor': {
        'healthy': False, 'monitoring': 'NOT_READY', 'journal': {'healthy': False},
        'persistence': {'emergency': 'POSITION_PERSISTENCE_FAILED'}, 'outbox': {'healthy': True},
        'entries_paused': True, 'startup_blocks': []}}, 'agents': []}
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['position_risk']['state'] == 'NOT READY'
    assert nodes['ordered_journal']['state'] == 'EMERGENCY'
    assert nodes['operator_controls']['state'] == 'PAUSED'
    assert any(e['from'] == 'operator_controls' and e['to'] == 'engine' for e in graph['trading']['edges'])
    trading['session']['position_monitor'].update(entries_paused=False, startup_blocks=['PRIOR_DAY_POSITION_UNRESOLVED'])
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    assert {n['id']: n for n in graph['trading']['nodes']}['operator_controls']['state'] == 'BLOCKED'


def test_real_order_mirror_is_visible_in_lineage():
    """7 Nov: PAPER_MODE is the single switch: true = dry run, false = real orders."""
    from app.config.settings import LiveConfig
    trading = {'session': {'state': 'ONLINE', 'live_orders': {'mode': 'LIVE', 'halted': '', 'done': '',
                                                               'trades': 1, 'day_pnl': -250.0}}, 'agents': []}
    intel = {'collector': {'state': 'CLOSED'}, 'sources': []}
    paper = dash.lineage(load_settings().with_overrides(live=LiveConfig(paper_mode=True)), trading, intel)
    node = {n['id']: n for n in paper['trading']['nodes']}['live_orders']
    assert node['state'].startswith('DRY RUN · 1 trades') and 'LIVE_STOP' in node['role']
    assert 'nothing sent' in node['role'] and 'live_orders_dry.jsonl' in node['role']
    assert any(e['from'] == 'engine' and e['to'] == 'live_orders' for e in paper['trading']['edges'])
    # 8 Nov (U4): the mirror also reads whether the paper position is still open.
    assert any(e['from'] == 'engine' and e['to'] == 'live_orders' and 'orphan' in e['label']
               for e in paper['trading']['edges'])
    assert 'retried until flat' in node['role'] and 'closed by the engine' in node['role']
    # 9 Nov: the engine watchdog relaunches the engine and can force-close the mirror.
    watchdog = {n['id']: n for n in paper['trading']['nodes']}['watchdog']
    assert 'engine_exit.json' in watchdog['role'] and 'max 6' in watchdog['role']
    pairs = {(e['from'], e['to']) for e in paper['trading']['edges']}
    assert ('watchdog', 'engine') in pairs and ('watchdog', 'live_orders') in pairs
    # 12 Nov: fresh-ask entry with bounded repricing; the daily summary reports the real account.
    assert 'fresh live ask' in node['role'] and 'LIVE_ENTRY_MAX_SLIPPAGE_PERCENT' in node['role']
    # 13 Nov (rc-.41): repricing is shown with its switch, off by default.
    assert 'LIVE_ENTRY_REPRICE_ENABLED=true (now OFF)' in node['role']
    # 13 Nov (rc-.42): capital allocation and the persistent pre-open gate.
    assert 'LIVE_CAPITAL_ALLOCATION' in node['role'] and 'pre-open gate PASS' in node['role']
    # 13 Nov: entry-time account isolation (fresh broker state, read-only).
    assert 'isolated account' in node['role'] and 'nothing cancelled' in node['role']
    gate_node = {n['id']: n for n in paper['trading']['nodes']}['preopen_gate']
    assert 'Nifty50-PreOpen-Gate' in gate_node['role'] and 'never touches LIVE_STOP' in gate_node['role']
    assert any(e['from'] == 'preopen_gate' and e['to'] == 'live_orders' for e in paper['trading']['edges'])
    assert any(e['from'] == 'live_orders' and e['to'] == 'alert_outbox' and 'REAL ACCOUNT' in e['label']
               for e in paper['trading']['edges'])
    # 23 Nov (rc-.47): never-placed paper trades are excluded from the consecutive-loss streak.
    assert any(e['from'] == 'live_orders' and e['to'] == 'engine' and 'loss streak' in e['label']
               and 'ENTRY_SKIPPED' in e['label'] and 'still count' in e['label']
               for e in paper['trading']['edges'])
    assert any(e['from'] == 'engine' and e['to'] == 'alert_outbox' and 'quote_observations' in e['label']
               and 'sequential total' in e['label']
               for e in paper['trading']['edges'])
    live = dash.lineage(load_settings().with_overrides(live=LiveConfig(paper_mode=False)), trading, intel)
    assert {n['id']: n for n in live['trading']['nodes']}['live_orders']['state'].startswith('LIVE · 1 trades')
    trading['session']['live_orders']['halted'] = 'EXIT_NOT_FILLED'
    live = dash.lineage(load_settings().with_overrides(live=LiveConfig(paper_mode=False)), trading, intel)
    assert {n['id']: n for n in live['trading']['nodes']}['live_orders']['state'] == 'HALTED'


def test_entry_policy_gap_hold_and_ai_health_are_visible_in_lineage():
    """Stabilization 2026-10-22: the paper entry policy in force, the held-intent
    outbox path, the flat-gap entry hold and AI health are shown, not inferred."""
    trading = {'session': {'state': 'ONLINE', 'ai_recovery': {'state': 'READY', 'health': 'DEGRADED'},
                           'position_monitor': {
        'healthy': True, 'monitoring': 'FLAT', 'journal': {'healthy': True}, 'persistence': {},
        'outbox': {'healthy': True}, 'entries_paused': False, 'startup_blocks': [],
        'entry_policy': 'recoverable', 'gap_hold_seconds': 120.0}}, 'agents': []}
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['operator_controls']['state'] == 'GAP HOLD'
    assert nodes['analyst']['state'] == 'DEGRADED'
    assert 'HELD' in nodes['alert_outbox']['role'] and 'recoverable' in nodes['alert_outbox']['role']
    assert any(e['from'] == 'engine' and e['to'] == 'alert_outbox' and 'held' in e['label']
               for e in graph['trading']['edges'])
    trading['session']['position_monitor'].update(entry_policy='strict', gap_hold_seconds=0)
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['operator_controls']['state'] == 'OPEN'
    assert 'SMTP receipt within 0.5 s' in nodes['alert_outbox']['role']
    trading['session']['position_monitor'].update(entry_policy='recoverable', same_day_recovery='UNVERIFIED')
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['operator_controls']['state'] == 'RECOVERING'
    assert 'exit notices held until the close is durable' in nodes['alert_outbox']['role']


def test_outbox_storage_fault_uses_published_subsystem_health():
    """rc-.9: the outbox and journal nodes show the engine's operational_health
    subsystems; an OPEN storage-fault episode is FAULTED even if a stale flag says healthy."""
    monitor = {'healthy': True, 'monitoring': 'FLAT', 'journal': {'healthy': False}, 'outbox': {'healthy': True}}
    health = {'healthy': False, 'unhealthy': ['outbox'], 'subsystems': {
        'journal': {'healthy': True, 'state': 'HEALTHY'},
        'outbox': {'healthy': False, 'state': 'FAULTED', 'episode': 'osf-0123456789abcdef'}}}
    trading = {'session': {'state': 'ONLINE', 'position_monitor': monitor, 'operational_health': health},
               'agents': []}
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['alert_outbox']['state'] == 'FAULTED' and nodes['ordered_journal']['state'] == 'HEALTHY'
    assert nodes['position_risk']['state'] == 'HEALTHY'                  # risk health is separate
    assert 'storage_fault.state' in nodes['alert_outbox']['role']
    watcher = next(n for n in graph['intel']['nodes'] if n['id'] == 'early_alerts')['role']
    assert 'alert outbox faulted' in watcher and 'storage_fault.state read directly' in watcher
    # rc-.10: risk-worker fault record, FAULTED state and the watcher's direct read.
    assert 'risk_worker_fault.json' in nodes['position_risk']['role']
    assert 'risk worker dead/faulted' in watcher and 'risk-worker fault' in watcher
    monitor['risk_worker_fault'] = {'state': 'OPEN', 'id': 'rwf-0123456789abcdef'}
    graph = dash.lineage(load_settings(), trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    assert {n['id']: n for n in graph['trading']['nodes']}['position_risk']['state'] == 'FAULTED'


def test_runtime_folder_and_mirror_are_visible_in_lineage(monkeypatch):
    """24 Oct: the runtime folder node shows where live writes go and whether the
    project data folder is a post-session mirror; journal and outbox feed it."""
    from dataclasses import replace
    trading = {'session': {'state': 'CLOSED'}, 'agents': []}
    settings = load_settings()
    local = replace(settings, storage=replace(settings.storage, data_dir='C:/NiftyData/runtime/data',
                                              log_dir='C:/NiftyData/runtime/logs', research_dir='data/research'))
    graph = dash.lineage(local, trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    nodes = {n['id']: n for n in graph['trading']['nodes']}
    assert nodes['runtime_storage']['state'] == 'LOCAL'
    assert 'post-session mirror' in nodes['runtime_storage']['role']
    edges = graph['trading']['edges']
    assert any(e['from'] == 'ordered_journal' and e['to'] == 'runtime_storage' for e in edges)
    assert any(e['from'] == 'alert_outbox' and e['to'] == 'runtime_storage' for e in edges)
    split = replace(local, storage=replace(local.storage, research_dir=''))
    graph = dash.lineage(split, trading, {'collector': {'state': 'CLOSED'}, 'sources': []})
    assert {n['id']: n for n in graph['trading']['nodes']}['runtime_storage']['state'] == 'CONFIG PROBLEM'


def test_every_intel_source_has_an_output_renderer_and_a_24h_window(tmp_path):
    from datetime import datetime, timedelta
    from intel.store import IntelStore, make_record
    store = IntelStore(tmp_path)
    now = datetime.now(dash.IST)
    yesterday_evening = now - timedelta(hours=6)
    store.append(make_record("market_news", "m1", {"headline": "RBI cuts rates", "scope": "MARKET_WIDE",
                                                   "importance": "HIGH", "nifty_impact": "POSITIVE",
                                                   "theme": "RBI_POLICY", "rationale": "x"},
                             observed_at=yesterday_evening, collected_at=yesterday_evening,
                             available_at=yesterday_evening, collection_mode="DERIVED"), now=yesterday_evening)
    store.append(make_record("institutional_flows", "FII|NSE_EQ|CASH|d",
                             {"kind": "FII", "segment": "NSE_EQ|CASH", "session_date": "2026-10-14",
                              "net_amount": -1305.0, "buy_amount": 10.0, "sell_amount": 20.0},
                             observed_at=yesterday_evening, collected_at=yesterday_evening,
                             available_at=yesterday_evening, collection_mode="LIVE"), now=yesterday_evening)
    out = dash.recent_outputs(store, now.date().isoformat())
    assert out["market_news"][0]["text"] == "RBI cuts rates"          # yesterday's file still shown
    assert "FII cash net -1,305 cr" in out["institutional_flows"][0]["text"]
    assert set(dash.SOURCE_LABELS) <= set(out) | {"news_sentiment"}


def test_rule_labelled_feed_items_render_without_a_sentiment(tmp_path):
    """21 Oct 02:40: a relevance-rule record (sentiment None) made /api/state return 500."""
    from datetime import datetime
    from intel.store import IntelStore, make_record
    store = IntelStore(tmp_path)
    now = datetime.now(dash.IST)
    feed = make_record("public_news_feeds", "f1", {"feed_id": "the_hindu", "headline": "Cricket final",
                                                         "url": "https://x/sport/a", "publisher": None,
                                                         "published_at": now.isoformat()},
                       observed_at=now, collected_at=now, source_time=now)
    store.append(feed, now=now)
    store.append(make_record("news_sentiment", "r1", {"article_id": "public_news_feeds:f1",
                                                      "article_revision": feed["revision"],
                                                      "model": "rule", "prompt_version": "url-section-v1",
                                                      "sentiment": None, "materiality": None,
                                                      "relevance": "NOT_ABOUT_COMPANY", "rationale": "rule"},
                             observed_at=now, collected_at=now, available_at=now, collection_mode="DERIVED"), now=now)
    out = dash.recent_outputs(store, now.date().isoformat())
    assert out["public_news_feeds"][0]["tag"].endswith("| RULE: NOT ASSESSED")
    assert out["news_sentiment"][0]["tag"].startswith("RULE: NOT ASSESSED")
