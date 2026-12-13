import csv
import json
import subprocess
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest

from app.alerts.base import DeliveryResult
from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_shadow_monitor import (
    EMAIL_DAILY_CAP,
    EMAIL_MIN_INTERVAL,
    MonitorInputError,
    _load_validated,
    _send_email_once,
    _collector_observation,
    check_monitor_health,
    run_cycle,
)


DAY = "2026-10-08"
START = datetime(2026, 10, 8, 9, 15, tzinfo=IST)
KEY = "NSE_INDEX|Nifty 50"


def write_inputs(folder: Path, *, snapshot_time=None, candle_count=36,
                 future_snapshot=False, system_health="HEALTHY", feed_state="CONNECTED",
                 duplicate_candle=False, malformed=False):
    folder.mkdir(parents=True, exist_ok=True)
    snapshot_time = snapshot_time or START + timedelta(minutes=5 * candle_count, seconds=2)
    candle_start = snapshot_time.replace(second=0, microsecond=0) - timedelta(minutes=5)
    snapshot_path = folder / "market_snapshots.csv"
    with snapshot_path.open("w", newline="", encoding="utf-8") as stream:
        fields = ["timestamp", "candle_start", "spot", "regime", "feed_state", "system_health"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        stamp = snapshot_time + (timedelta(minutes=1) if future_snapshot else timedelta())
        writer.writerow({"timestamp": stamp.isoformat(), "candle_start": candle_start.isoformat(),
                         "spot": "22000", "regime": "TRENDING_UP",
                         "feed_state": feed_state, "system_health": system_health})
    candle_path = folder / "candles_5m.csv"
    with candle_path.open("w", newline="", encoding="utf-8") as stream:
        fields = ["timestamp", "instrument_key", "interval_minutes", "open", "high", "low", "close", "volume", "closed"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for index in range(candle_count):
            start = START + timedelta(minutes=5 * index)
            value = 22000 + (index % 7) * 5
            writer.writerow({"timestamp": start.isoformat(), "instrument_key": KEY,
                             "interval_minutes": 5, "open": value, "high": value + 3,
                             "low": value - 3, "close": value + 1,
                             "volume": 0, "closed": "true"})
            if duplicate_candle and index == 1:
                writer.writerow({"timestamp": start.isoformat(), "instrument_key": KEY,
                                 "interval_minutes": 5, "open": value, "high": value + 3,
                                 "low": value - 3, "close": value + 1,
                                 "volume": 0, "closed": "true"})
        if malformed:
            stream.write("not-a-time,NSE_INDEX|Nifty 50,5,nan,1,0,1,0,true\n")
    return snapshot_time


def test_validated_snapshot_selects_latest_closed_fresh_same_day_data(tmp_path):
    snap_time = write_inputs(tmp_path / DAY)

    validated = _load_validated(tmp_path / DAY, now=snap_time + timedelta(seconds=5))

    assert validated.as_of == snap_time
    assert validated.candles[-1].start + timedelta(minutes=5) <= validated.as_of
    assert validated.regime == "TRENDING_UP"
    assert len(validated.source_data_id) == 64


def test_proposed_0927_ten_minute_cadence_aligns_to_recent_engine_closes(tmp_path):
    for minute in (27, 37, 47, 57):
        monitor_at = datetime(2026, 10, 8, 9, minute, tzinfo=IST)
        engine_snapshot_at = monitor_at.replace(minute=minute - 2, second=2)
        folder = tmp_path / str(minute)
        write_inputs(folder, snapshot_time=engine_snapshot_at, candle_count=12)

        validated = _load_validated(folder, now=monitor_at)

        assert (monitor_at - validated.as_of).total_seconds() == 118
        assert validated.candles[-1].start + timedelta(minutes=5) <= validated.as_of


def test_proposed_0927_10minute_cadence_accepts_engine_closed_snapshots(tmp_path):
    for minute in (27, 37, 47, 57):
        monitor_at = datetime(2026, 10, 8, 9, minute, tzinfo=IST)
        engine_snapshot_at = monitor_at.replace(minute=minute - 2, second=2)
        folder = tmp_path / f"cadence-{minute}"
        count = int(((engine_snapshot_at.replace(second=0, microsecond=0)
                  - timedelta(minutes=5) - START).total_seconds()) // 300) + 1
        write_inputs(folder, snapshot_time=engine_snapshot_at, candle_count=count)

        validated = _load_validated(folder, now=monitor_at)

        assert (monitor_at - validated.as_of).total_seconds() == 118
        assert validated.candles[-1].start + timedelta(minutes=5) <= validated.as_of


def test_rejects_stale_future_malformed_and_duplicate_inputs(tmp_path):
    folder = tmp_path / DAY
    stale = write_inputs(folder, candle_count=36)
    with pytest.raises(MonitorInputError, match="stale"):
        _load_validated(folder, now=stale + timedelta(minutes=11))

    future_dir = tmp_path / "future"
    future = write_inputs(future_dir, candle_count=36)
    with pytest.raises(MonitorInputError, match="future-dated"):
        _load_validated(future_dir, now=future - timedelta(seconds=1))

    duplicate_dir = tmp_path / "duplicate"
    duplicate = write_inputs(duplicate_dir, candle_count=36, duplicate_candle=True)
    with pytest.raises(MonitorInputError, match="duplicate"):
        _load_validated(duplicate_dir, now=duplicate + timedelta(seconds=1))

    malformed_dir = tmp_path / "malformed"
    malformed = write_inputs(malformed_dir, candle_count=36, malformed=True)
    with pytest.raises((MonitorInputError, ValueError)):
        _load_validated(malformed_dir, now=malformed + timedelta(seconds=1))

    disconnected_dir = tmp_path / "disconnected"
    disconnected = write_inputs(disconnected_dir, candle_count=36,
                                feed_state="DISCONNECTED", system_health="UNHEALTHY")
    observed = _load_validated(disconnected_dir, now=disconnected + timedelta(seconds=1))
    assert {"FEED_DISCONNECTED", "SYSTEM_UNHEALTHY"} <= set(observed.quality_flags)


def test_monitor_marks_feed_reconnection_in_snapshot_history(tmp_path):
    folder = tmp_path / DAY
    snap_time = write_inputs(folder, candle_count=36)
    next_time = snap_time + timedelta(minutes=5)
    next_start = snap_time.replace(second=0, microsecond=0)
    with (folder / "market_snapshots.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["timestamp", "candle_start", "spot", "regime", "feed_state", "system_health"])
        writer.writerow([snap_time.isoformat(),
                         (snap_time.replace(second=0, microsecond=0) - timedelta(minutes=5)).isoformat(),
                         22000, "TRENDING_UP", "DISCONNECTED", "UNHEALTHY"])
        writer.writerow([next_time.isoformat(), next_start.isoformat(), 22000,
                         "TRENDING_UP", "CONNECTED", "HEALTHY"])
    with (folder / "candles_5m.csv").open("a", encoding="utf-8") as stream:
        value = 22000
        stream.write(f"{next_start.isoformat()},{KEY},5,{value},{value + 3},{value - 3},{value + 1},0,true\n")

    validated = _load_validated(folder, now=next_time + timedelta(seconds=1))

    assert "FEED_RECONNECTED" in validated.quality_flags


def test_collector_reconnection_is_read_only_and_visible(tmp_path, monkeypatch):
    from research import chart_shadow_monitor
    intel_root = tmp_path / "intel-data"
    intel_root.mkdir()
    (tmp_path / "intel").mkdir()
    (tmp_path / "intel" / "intel_config_news.json").write_text(
        json.dumps({"data_dir": str(intel_root)}), encoding="utf-8")
    now = START + timedelta(hours=1)
    (intel_root / "collector_status.json").write_text(json.dumps({
        "state": "RUNNING", "updated_at": now.isoformat()
    }), encoding="utf-8")
    monkeypatch.setattr(chart_shadow_monitor, "ROOT", tmp_path)

    state, flags = _collector_observation(tmp_path, now, "STOPPED")

    assert state == "RUNNING"
    assert flags == ("INTEL_COLLECTOR_RECONNECTED",)
    assert json.loads((intel_root / "collector_status.json").read_text()) ["state"] == "RUNNING"


def test_stale_collector_heartbeat_is_not_treated_as_running(tmp_path, monkeypatch):
    from research import chart_shadow_monitor
    intel_root = tmp_path / "intel-data"
    intel_root.mkdir()
    (tmp_path / "intel").mkdir()
    (tmp_path / "intel" / "intel_config_news.json").write_text(
        json.dumps({"data_dir": str(intel_root)}), encoding="utf-8")
    now = START + timedelta(hours=1)
    (intel_root / "collector_status.json").write_text(json.dumps({
        "state": "RUNNING", "updated_at": (now - timedelta(minutes=6)).isoformat()
    }), encoding="utf-8")
    monkeypatch.setattr(chart_shadow_monitor, "ROOT", tmp_path)

    state, flags = _collector_observation(tmp_path, now, "STOPPED")

    assert state == "RUNNING"
    assert set(flags) == {"INTEL_COLLECTOR_STALE", "INTEL_COLLECTOR_RECONNECTED_AFTER_STALE"}


def test_running_collector_fresh_after_prior_stale_running_heartbeat_is_reconnected(tmp_path, monkeypatch):
    from research import chart_shadow_monitor
    intel_root = tmp_path / "intel-data"
    intel_root.mkdir()
    (tmp_path / "intel").mkdir()
    (tmp_path / "intel" / "intel_config_news.json").write_text(
        json.dumps({"data_dir": str(intel_root)}), encoding="utf-8")
    now = START + timedelta(hours=1)
    (intel_root / "collector_status.json").write_text(json.dumps({
        "state": "RUNNING", "updated_at": now.isoformat()
    }), encoding="utf-8")
    monkeypatch.setattr(chart_shadow_monitor, "ROOT", tmp_path)

    state, flags = _collector_observation(tmp_path, now, "RUNNING",
                                          previous_flags=("INTEL_COLLECTOR_STALE",))

    assert state == "RUNNING"
    assert flags == ("INTEL_COLLECTOR_RECONNECTED",)


def test_manual_cli_missing_sunday_data_returns_and_persists_precise_failure(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "out"
    command = [sys.executable, "-m", "research.chart_shadow_monitor",
               "--data-dir", str(data_dir), "--output-dir", str(output_dir),
               "--now", "2026-10-18T12:00:00+05:30"]
    result = subprocess.run(command, capture_output=True, text=True, check=False,
                            timeout=30)

    assert result.returncode == 1
    response = json.loads(result.stdout.strip())
    assert response["status"] == "FAILED"
    attempts = [json.loads(line) for line in (output_dir / "monitor_attempts.jsonl").read_text().splitlines()]
    assert attempts[-1]["failure"].startswith("MISSING_MARKET_SNAPSHOT:")
    assert "FileNotFoundError" in attempts[-1]["failure"]


def test_long_observation_gap_is_visible_even_when_next_source_is_stale(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "out"
    snapshot_time = write_inputs(data_dir / DAY)
    first = run_cycle(data_dir=data_dir, output_dir=output_dir,
                      now=snapshot_time + timedelta(seconds=1))
    second = run_cycle(data_dir=data_dir, output_dir=output_dir,
                       now=snapshot_time + timedelta(minutes=21))
    records = [json.loads(line) for line in (output_dir / "monitor_attempts.jsonl").read_text().splitlines()]

    assert first.status == "COMPLETE"
    assert second.status == "FAILED"
    assert records[-1]["observation_gap"] is True
    assert "OBSERVATION_GAP_OVER_20M" in records[-1]["operational_flags"]
    assert records[-1]["failure"].startswith("latest market snapshot is stale")


def test_restarted_or_overlapping_previous_cycle_is_flagged_not_repaired(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "out"
    snap_time = write_inputs(data_dir / DAY)
    output_dir.mkdir()
    (output_dir / "monitor_attempts.jsonl").write_text(json.dumps({
        "at": (snap_time - timedelta(minutes=15)).isoformat(),
        "status": "FAILED", "failure": "CYCLE_LOCKED", "collector_state": "RUNNING"
    }) + "\n", encoding="utf-8")

    result = run_cycle(data_dir=data_dir, output_dir=output_dir,
                       now=snap_time + timedelta(seconds=1))

    assert result.status == "COMPLETE"
    attempt = json.loads((output_dir / "monitor_attempts.jsonl").read_text().splitlines()[-1])
    assert "POSSIBLE_MONITOR_RESTART_OR_PRIOR_OVERLAP" in attempt["operational_flags"]
    assert not (output_dir / "monitor_cycle.lock").exists()


def test_cycle_persists_report_chart_health_and_recovers_identical_observation(tmp_path):
    data_dir = tmp_path / "data"
    snap_time = write_inputs(data_dir / DAY)
    output_dir = tmp_path / "research" / "monitor"
    now = snap_time + timedelta(seconds=2)

    first = run_cycle(data_dir=data_dir, output_dir=output_dir, now=now)
    second = run_cycle(data_dir=data_dir, output_dir=output_dir, now=now)

    assert first.status == "COMPLETE" and first.observation_id
    assert second.observation_id == first.observation_id
    assert Path(first.report_path).exists() and Path(first.chart_path).exists()
    assert Path(first.chart_path).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    markdown = Path(first.report_path).read_text(encoding="utf-8")
    assert "Market regime: TRENDING_UP" in markdown
    assert "Supporting Evidence" in markdown and "Conflicting Evidence" in markdown
    assert "entry" not in markdown.lower() and "target" not in markdown.lower()
    health = json.loads(Path(first.health_path).read_text(encoding="utf-8"))
    assert health["status"] in {"HEALTHY", "HEALTHY_WITH_WARNINGS"}
    attempts = (output_dir / "monitor_attempts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(attempts) == 2


def test_failure_is_persisted_and_cycle_lock_blocks_overlap(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "out"
    snap_time = write_inputs(data_dir / DAY)
    (output_dir).mkdir()
    lock = output_dir / "monitor_cycle.lock"
    lock.write_text("another process", encoding="utf-8")

    locked = run_cycle(data_dir=data_dir, output_dir=output_dir,
                       now=snap_time + timedelta(seconds=1))
    lock.unlink()
    failed = run_cycle(data_dir=data_dir, output_dir=output_dir,
                       now=snap_time + timedelta(minutes=11))

    assert locked.status == "FAILED" and locked.reason
    assert failed.status == "FAILED" and failed.reason.startswith("latest market snapshot is stale")
    records = [json.loads(line) for line in (output_dir / "monitor_attempts.jsonl").read_text().splitlines()]
    assert [record["status"] for record in records] == ["FAILED", "FAILED"]
    assert json.loads((output_dir / "monitor_health.json").read_text())["status"] == "FAILED"


def test_email_is_opt_in_deduplicated_rate_limited_and_capped(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "out"
    snap_time = write_inputs(data_dir / DAY)
    sent = []

    def sender(subject, body, attachments):
        assert "Research" in subject
        assert "no trade proposal" in body
        assert attachments[0][2:] == ("image", "png")
        sent.append(subject)
        return DeliveryResult("email", True, 1)

    baseline = run_cycle(data_dir=data_dir, output_dir=output_dir, now=snap_time + timedelta(seconds=1))
    first = run_cycle(data_dir=data_dir, output_dir=output_dir,
                      now=snap_time + timedelta(seconds=1), send_email=True,
                      email_sender=sender)
    duplicate = run_cycle(data_dir=data_dir, output_dir=output_dir,
                          now=snap_time + timedelta(seconds=2), send_email=True,
                          email_sender=sender)

    assert baseline.email_status == "DISABLED"
    assert first.email_status == "SENT"
    assert duplicate.email_status == "DUPLICATE_SUPPRESSED"
    assert len(sent) == 1
    assert EMAIL_DAILY_CAP > 0


def test_email_cooldown_cap_and_failure_status_are_persistent(tmp_path):
    state_path = tmp_path / "email_state.json"
    now = START + timedelta(hours=1)
    state_path.write_text(json.dumps({
        "day": DAY, "successful_email_fingerprints": ["old"],
        "last_email_at": (now - timedelta(minutes=1)).isoformat(),
        "email_success_count": 1,
    }), encoding="utf-8")
    calls = []

    def sender(*args):
        calls.append(args)
        return DeliveryResult("email", False, 3, "SMTPError")

    cooldown = _send_email_once(state_path=state_path, day=now.date(), fingerprint="new",
                                subject="subject", body="body", chart_path=tmp_path / "chart.png",
                                now=now, sender=sender)
    state_path.write_text(json.dumps({
        "day": DAY, "successful_email_fingerprints": [],
        "last_email_at": None, "email_success_count": EMAIL_DAILY_CAP,
    }), encoding="utf-8")
    capped = _send_email_once(state_path=state_path, day=now.date(), fingerprint="another",
                              subject="subject", body="body", chart_path=tmp_path / "chart.png",
                              now=now, sender=sender)
    state_path.write_text(json.dumps({
        "day": DAY, "successful_email_fingerprints": [],
        "last_email_at": None, "email_success_count": 0,
    }), encoding="utf-8")
    (tmp_path / "chart.png").write_bytes(b"png")
    failed = _send_email_once(state_path=state_path, day=now.date(), fingerprint="failure",
                              subject="subject", body="body", chart_path=tmp_path / "chart.png",
                              now=now + EMAIL_MIN_INTERVAL, sender=sender)

    assert cooldown == "COOLDOWN"
    assert capped == "DAILY_CAP"
    assert failed == "FAILED_SMTPError"
    assert len(calls) == 1
    assert json.loads(state_path.read_text(encoding="utf-8"))["email_success_count"] == 0


def test_email_delivery_failure_is_recorded_without_losing_observation(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "out"
    snap_time = write_inputs(data_dir / DAY)

    def failed_sender(subject, body, attachments):
        return DeliveryResult("email", False, 3, "SMTPError")

    result = run_cycle(data_dir=data_dir, output_dir=output_dir,
                       now=snap_time + timedelta(seconds=1), send_email=True,
                       email_sender=failed_sender)

    assert result.status == "COMPLETE"
    assert result.email_status == "FAILED_SMTPError"
    attempts = [json.loads(line) for line in (output_dir / "monitor_attempts.jsonl").read_text().splitlines()]
    assert attempts[-1]["status"] == "COMPLETE"
    assert attempts[-1]["email_status"] == "FAILED_SMTPError"
    assert Path(result.report_path).exists() and Path(result.chart_path).exists()


def test_engine_blind_alert_state_is_not_shared_or_suppressed_by_monitor_email(tmp_path):
    data_dir, output_dir = tmp_path / "data", tmp_path / "monitor"
    snap_time = write_inputs(data_dir / DAY)
    critical_state = data_dir / "early_alerts" / f"{DAY}.json"
    critical_state.parent.mkdir(parents=True)
    critical_payload = {"day": DAY, "sent": {"engine_blind": snap_time.isoformat()}, "count": 1}
    critical_state.write_text(json.dumps(critical_payload), encoding="utf-8")
    before = critical_state.read_bytes()

    result = run_cycle(data_dir=data_dir, output_dir=output_dir,
                       now=snap_time + timedelta(seconds=1), send_email=False)

    assert result.status == "COMPLETE"
    assert critical_state.read_bytes() == before
    assert not (data_dir / "early_alerts" / "monitor_email_state.json").exists()


def test_ai_outage_and_order_path_are_not_dependencies():
    source = Path(__file__).parents[1] / "research" / "chart_shadow_monitor.py"
    text = source.read_text(encoding="utf-8").lower()
    assert "app.engine" not in text
    assert "app.broker" not in text
    assert "analysis_engine" not in text
    assert "risk_engine" not in text
    assert "execution.dryfire" not in text
    assert "openai" not in text and "anthropic" not in text


def test_health_check_reports_stale_failure_and_lock_without_repairing(tmp_path):
    now = START + timedelta(hours=2)
    (tmp_path / "monitor_health.json").write_text(json.dumps({
        "checked_at": (now - timedelta(hours=1)).isoformat(), "status": "FAILED"
    }), encoding="utf-8")
    lock = tmp_path / "monitor_cycle.lock"
    lock.write_text("owner pid", encoding="utf-8")

    health = check_monitor_health(tmp_path, now=now)

    assert health.status == "DEGRADED"
    assert {"CYCLE_LOCK_PRESENT", "MONITOR_HEALTH_STALE", "LAST_CYCLE_FAILED"} <= set(health.warnings)
    assert lock.exists()


def test_health_check_degrades_on_newer_failed_attempt_even_if_health_json_is_old_ok(tmp_path):
    now = START + timedelta(hours=2)
    (tmp_path / "monitor_health.json").write_text(json.dumps({
        "checked_at": (now - timedelta(minutes=1)).isoformat(), "status": "HEALTHY"
    }), encoding="utf-8")
    (tmp_path / "monitor_attempts.jsonl").write_text(json.dumps({
        "at": now.isoformat(), "status": "FAILED", "failure": "CYCLE_LOCKED"
    }) + "\n", encoding="utf-8")

    health = check_monitor_health(tmp_path, now=now + timedelta(seconds=1))

    assert health.status == "DEGRADED"
    assert "LAST_CYCLE_FAILED" in health.warnings
