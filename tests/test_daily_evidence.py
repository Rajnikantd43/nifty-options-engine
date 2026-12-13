import csv
import json
from datetime import date
import pytest
from research.daily_evidence import build, write

DAY = date(2026, 10, 13)


def put(root, name, records):
    folder = root / str(DAY)
    folder.mkdir(exist_ok=True)
    with (folder / name).open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def final(root):
    put(root, "system_events.csv", [dict(timestamp="2026-10-13T15:40:00+05:30", event="session ended")])


def test_requires_final_record(tmp_path):
    with pytest.raises(ValueError): build(tmp_path, DAY)


def test_active_writer_and_restart_refused(tmp_path):
    from app.utils.session_lock import SessionLock
    final(tmp_path)
    lock = SessionLock(tmp_path / "RUNNING.lock")
    assert lock.acquire()
    try:
        with pytest.raises(ValueError, match="active"): build(tmp_path, DAY)
    finally:
        lock.release()
    put(tmp_path, "system_events.csv", [dict(timestamp="2026-10-13T15:40:00+05:30", event="session ended"),
                                        dict(timestamp="2026-10-13T15:41:00+05:30", event="indicators ready")])
    with pytest.raises(ValueError, match="Latest"): build(tmp_path, DAY)


def test_failed_job_recovers_without_duplicate(tmp_path):
    from research.evidence_jobs import run_pending
    out = tmp_path / "reports"
    assert run_pending(tmp_path, out, DAY)[0]["state"] == "FAILED"
    final(tmp_path)
    assert run_pending(tmp_path, out)[0]["state"] == "COMPLETE"
    assert run_pending(tmp_path, out, DAY) == []


def test_corrupt_artifact_repaired(tmp_path):
    final(tmp_path)
    p = write(tmp_path, DAY, tmp_path / "reports")
    p.write_text("{")
    assert write(tmp_path, DAY, tmp_path / "reports") == p
    assert json.loads(p.read_text())["schema_version"] == 2
    assert p.with_suffix(".complete.json").exists()


def test_latest_position_unpriced_excluded_and_idempotent(tmp_path):
    final(tmp_path)
    put(tmp_path, "claude_predictions.csv", [dict(direction_result="")])
    put(tmp_path, "paper_trades.csv", [dict(position_id="a", status="OPEN", total_pnl="0", exit_premium="", exit_reason=""),
        dict(position_id="a", status="CLOSED", total_pnl="-50", exit_premium="10", exit_reason="STOP_LOSS"),
        dict(position_id="b", status="CLOSED", total_pnl="99", exit_premium="", exit_reason="UNKNOWN")])
    p = write(tmp_path, DAY, tmp_path / "out")
    assert write(tmp_path, DAY, tmp_path / "out") == p
    r = json.loads(p.read_text())
    assert r["engine"]["net"] == -50
    assert r["engine"]["closed"] == 2
    assert len(r["quality"]["missing_minutes"]) == 375
    assert r["predictions"]["independently_scored"] == 0


def test_lineage_daily_report_is_review_only():
    import inspect
    from scripts.agent_dashboard import lineage
    source = inspect.getsource(lineage)
    assert '"id": "daily_evidence"' in source
    assert 'persistent jobs, max 3 attempts' in source
    assert '"from": "daily_evidence", "to": "research_director"' in source
    assert '"from": "daily_evidence", "to": "promotion_gate"' not in source
