import json
from datetime import datetime

from scripts.watch_shadow_agents import load_latest, parse_task_schedule, render_dashboard


def test_monitor_reads_latest_report_and_shows_agent_input_mapping(tmp_path):
    data = tmp_path / "data"
    report_path = data / "shadow_agents" / "2026-10-12" / "cycle-0935.json"
    report_path.parent.mkdir(parents=True)
    report_path.write_text(json.dumps({
        "snapshot_time": "2026-10-12T09:35:00+05:30",
        "production_decision": "NO_TRADE",
        "shadow_agents": {
            "summary": {"warning_count": 1, "blocked_count": 0, "info_count": 2},
            "alerts": [{"name": "news", "status": "OK", "confidence": "LOW",
                        "summary": "News feed status is NO_RECENT_NEWS; 0 eligible articles were supplied.",
                        "reasons": ["news_status:NO_RECENT_NEWS"], "execution_enabled": False}],
        },
    }), encoding="utf-8")
    (data / "runtime_status.json").write_text(json.dumps({
        "timestamp": "2026-10-12T09:35:01+05:30", "running": True, "feed": "CONNECTED",
        "analysis_schedule": {"interval_minutes": 5, "next_cycle_at": "2026-10-12T09:40:02+05:30"},
        "shadow_agents": {"enabled": True, "completed": 1, "dropped": 0,
                          "cycle_state": "REST", "agents": {"news": {"state": "REST"}}},
    }), encoding="utf-8")

    heartbeat, report, found_path = load_latest(data)
    rendered = render_dashboard(heartbeat, report, found_path, True, data,
                                email_status={"enabled": True, "ready": True},
                                task_info={"state": "Enabled", "next_run": "12-10-2026 09:05:00"},
                                now=datetime.fromisoformat("2026-10-12T09:35:02+05:30"))

    assert found_path == report_path
    assert "[news] REST | alert=OK" in rendered
    assert "Reads: news_context" in rendered
    assert "Next analysis cycle: 2026-10-12T09:40:02+05:30 (5m cadence)" in rendered
    assert "[global_cues] REST | alert=NO RESULT" in rendered
    assert "Trading-agent email alerts: enabled, ready" in rendered
    assert "Public-feed email alerts: not configured" in rendered
    assert "Auto-start task: Enabled | next run: 12-10-2026 09:05:00" in rendered
    assert "execution_enabled=false" in rendered


def test_monitor_explains_when_latest_report_predates_agent_outputs(tmp_path):
    report = {"snapshot_time": "2026-10-09T15:35:00+05:30", "production_decision": "NO_TRADE"}

    rendered = render_dashboard({}, report, tmp_path / "cycle-1535.json", True, tmp_path)

    assert "predates the child-agent integration" in rendered
    assert "[news] OFFLINE | alert=NO RESULT" in rendered


def test_task_schedule_parser_extracts_state_and_next_run_only():
    output = """TaskName: \\Nifty50-Paper-Analysis
Next Run Time: 12-10-2026 09:05:00
Scheduled Task State: Enabled
"""

    assert parse_task_schedule(output) == {
        "state": "Enabled", "next_run": "12-10-2026 09:05:00"}


def test_monitor_marks_disabled_agents_instead_of_resting(tmp_path):
    heartbeat = {
        "timestamp": "2026-10-12T09:35:01+05:30", "running": True,
        "shadow_agents": {"enabled": False, "cycle_state": "REST", "agents": {}},
    }

    rendered = render_dashboard(
        heartbeat, None, None, False, tmp_path,
        now=datetime.fromisoformat("2026-10-12T09:35:02+05:30"),
    )

    assert "Pipeline: DISABLED" in rendered
    assert "[news] DISABLED" in rendered


def test_monitor_shows_separate_overnight_news_and_social_feeds(tmp_path):
    rendered = render_dashboard(
        {}, None, None, True, tmp_path,
        intel_status={
            "state": "RUNNING", "updated_at": "2026-10-12T09:35:01+05:30",
            "sources": {"public_news_feeds": {
                "state": "OK", "feed_id": "reddit_india_investments",
                "platform": "reddit", "at": "2026-10-12T09:35:00+05:30",
                "items_stored": 2,
            }},
        },
        public_feeds=[{"id": "reddit_india_investments", "platform": "reddit",
                       "publisher": "Reddit r/IndiaInvestments"}],
        feed_records={
            "polls": {"reddit_india_investments": {
                "observed_at": "2026-10-12T09:35:00+05:30", "items_seen": 4,
            }},
            "outputs": {"reddit_india_investments": {
                "headline": "Community post headline", "observed_at": "2026-10-12T09:34:00+05:30",
            }},
        },
        now=datetime.fromisoformat("2026-10-12T09:35:02+05:30"),
    )

    assert "Overnight news/social collector: RUNNING" in rendered
    assert "[reddit_india_investments] OK" in rendered
    assert "Latest: Community post headline" in rendered