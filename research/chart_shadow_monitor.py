"""One-shot, read-only NIFTY chart observation workflow (never auto-scheduled).

Default operation reads today's engine CSVs and writes only below
research/reports/chart_shadow_monitor. Email is disabled unless --send-email is
explicitly supplied. No broker, AI, strategy, risk, or order path is imported.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, time as dtime
from pathlib import Path
from typing import Callable, Sequence

from app.alerts.base import DeliveryResult
from app.alerts.email import EmailNotifier
from app.config.settings import load_settings
from app.market_data.models import Candle
from app.utils.time_utils import IST, parse_iso, regular_session_interval, require_aware
from research.chart_monitor_report import (
    MarketObservationReport,
    ResearchCandidateAnnotation,
    build_observation_report,
    render_observation_report,
)
from research.chart_phase2 import analyze_chart
from research.chart_phase2_render import render_detected_chart
from research.chart_research_adapter import ResearchChartSnapshot, adapt_phase2_result


WORKFLOW_VERSION = "chart-shadow-monitor/1.0.0"
ROOT = Path(__file__).resolve().parents[1]
MAX_SNAPSHOT_AGE = timedelta(minutes=10)
MAX_CANDLE_AGE = timedelta(minutes=10)
EMAIL_MIN_INTERVAL = timedelta(minutes=10)
EMAIL_DAILY_CAP = 3
EXPECTED_OBSERVATION_INTERVAL = timedelta(minutes=10)
OBSERVATION_GAP_MULTIPLIER = 2
COLLECTOR_STALE_AFTER = timedelta(minutes=5)


class MonitorInputError(ValueError):
    """Latest data is malformed, future-dated, stale, or incomplete."""


@dataclass(frozen=True)
class ValidatedMonitorInput:
    day: date
    as_of: datetime
    regime: str
    source_data_id: str
    candles: tuple[Candle, ...]
    quality_flags: tuple[str, ...]
    snapshot_row: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class MonitorCycleResult:
    status: str
    observation_id: str | None
    as_of: datetime | None
    report_path: str | None
    chart_path: str | None
    email_status: str
    health_path: str
    reason: str | None = None


@dataclass(frozen=True)
class MonitorHealth:
    status: str
    checked_at: datetime
    last_cycle_at: datetime | None
    last_cycle_status: str
    age_seconds: float | None
    lock_present: bool
    warnings: tuple[str, ...]


def _digest(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=True, allow_nan=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _number(row: dict[str, str], name: str) -> float:
    try:
        value = float(row[name])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise MonitorInputError(f"invalid numeric field: {name}") from None
    import math
    if not math.isfinite(value):
        raise MonitorInputError(f"non-finite numeric field: {name}")
    return value


def _read_csv(path: Path) -> list[dict[str, str]]:
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            if not reader.fieldnames:
                raise MonitorInputError(f"empty CSV: {path.name}")
            return list(reader)
    except OSError as error:
        raise MonitorInputError(f"cannot read {path.name}: {type(error).__name__}") from None


def _load_validated(day_dir: Path, *, now: datetime,
                    max_snapshot_age: timedelta = MAX_SNAPSHOT_AGE,
                    max_candle_age: timedelta = MAX_CANDLE_AGE) -> ValidatedMonitorInput:
    now = require_aware(now)
    snapshots = _read_csv(day_dir / "market_snapshots.csv")
    required_snapshot = {"timestamp", "candle_start", "spot", "regime", "feed_state", "system_health"}
    if not required_snapshot.issubset(snapshots[0]):
        raise MonitorInputError("market_snapshots.csv missing required columns")
    parsed_snapshot_times = [parse_iso(row["timestamp"]) for row in snapshots]
    if len(parsed_snapshot_times) != len(set(parsed_snapshot_times)):
        raise MonitorInputError("duplicate market snapshot timestamps")
    if parsed_snapshot_times != sorted(parsed_snapshot_times):
        raise MonitorInputError("market snapshot timestamps are out of order")
    as_of = parsed_snapshot_times[-1]
    if as_of > now:
        raise MonitorInputError("latest market snapshot is future-dated")
    if now - as_of > max_snapshot_age:
        raise MonitorInputError("latest market snapshot is stale")
    if _number(snapshots[-1], "spot") <= 0:
        raise MonitorInputError("latest market snapshot spot must be positive")
    candle_start = parse_iso(snapshots[-1]["candle_start"])
    if candle_start + timedelta(minutes=5) > as_of:
        raise MonitorInputError("latest market snapshot references an unclosed candle")

    raw_candles = _read_csv(day_dir / "candles_5m.csv")
    required_candle = {"timestamp", "instrument_key", "interval_minutes", "open", "high", "low", "close", "closed"}
    if not required_candle.issubset(raw_candles[0]):
        raise MonitorInputError("candles_5m.csv missing required columns")
    selected = []
    for row in raw_candles:
        start = parse_iso(row["timestamp"])
        if start.date() != as_of.date() or start + timedelta(minutes=5) > as_of:
            continue
        if row["closed"].strip().lower() != "true":
            continue
        interval = int(row["interval_minutes"])
        if interval != 5 or not regular_session_interval(start, interval) or start.weekday() >= 5:
            raise MonitorInputError("unsupported interval or special-session candle")
        opening, high, low, close = (_number(row, key) for key in ("open", "high", "low", "close"))
        if min(opening, high, low, close) <= 0 or low > min(opening, close) or high < max(opening, close):
            raise MonitorInputError("invalid OHLC candle")
        selected.append(Candle(row["instrument_key"], start, interval, opening, high, low, close,
                               volume=int(float(row.get("volume") or 0)), closed=True))
    starts = [c.start for c in selected]
    if not selected:
        raise MonitorInputError("no closed current-session candles available")
    if len(starts) != len(set(starts)):
        raise MonitorInputError("duplicate current-session candle timestamps")
    if starts != sorted(starts):
        raise MonitorInputError("current-session candles are out of order")
    if starts[-1] != candle_start:
        raise MonitorInputError("snapshot candle_start is not the latest available closed candle")
    latest_close = starts[-1] + timedelta(minutes=5)
    if as_of - latest_close > max_candle_age:
        raise MonitorInputError("latest closed candle is stale")
    if any(b.start - a.start != timedelta(minutes=5) for a, b in zip(selected, selected[1:])):
        # Gaps are reportable but cannot be promoted to a clean observation.
        quality = ("INCOMPLETE_CANDLE_SEQUENCE",)
    else:
        quality = ()
    if snapshots[-1]["feed_state"].upper() != "CONNECTED":
        quality = (*quality, "FEED_" + snapshots[-1]["feed_state"].upper())
    elif any(row.get("feed_state", "").upper() != "CONNECTED" for row in snapshots[:-1]):
        quality = (*quality, "FEED_RECONNECTED")
    if snapshots[-1]["system_health"].upper() != "HEALTHY":
        quality = (*quality, "SYSTEM_" + snapshots[-1]["system_health"].upper())
    source_id = _digest({
        "snapshot": snapshots[-1],
        "candles": [(c.start.isoformat(), c.open, c.high, c.low, c.close, c.volume) for c in selected],
    })
    return ValidatedMonitorInput(day=as_of.date(), as_of=as_of,
                                 regime=snapshots[-1].get("regime") or "UNKNOWN",
                                 source_data_id=source_id, candles=tuple(selected),
                                 quality_flags=tuple(sorted(set(quality))),
                                 snapshot_row=tuple(sorted(snapshots[-1].items())))


def _atomic_create(path: Path, payload: bytes) -> bool:
    """Atomically publish a new immutable artifact; return False if it exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".chart-monitor-",
                                         delete=False) as stream:
            temp_name = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_name, path)
            return True
        except FileExistsError:
            return False
    finally:
        if temp_name is not None:
            temp_name.unlink(missing_ok=True)


def _append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(row, sort_keys=True, separators=(",", ":"), default=str) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _last_attempt(path: Path) -> dict | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        if not lines:
            return None
        value = json.loads(lines[-1])
        return value if isinstance(value, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"status": "UNKNOWN", "failure": "ATTEMPT_LEDGER_UNREADABLE"}


def _collector_observation(root: Path, now: datetime, previous_state: str | None,
                          previous_flags: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
    """Read collector status only; never starts, contacts, or controls the collector."""
    config_path = root / "intel" / "intel_config_news.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        data_dir = Path(config["data_dir"])
        status = json.loads((data_dir / "collector_status.json").read_text(encoding="utf-8"))
        state = str(status.get("state", "UNKNOWN")).upper()
        updated = require_aware(datetime.fromisoformat(status["updated_at"]))
        if updated > now:
            return state, ("INTEL_COLLECTOR_FUTURE_DATED",)
        if now - updated > COLLECTOR_STALE_AFTER:
            flags = ["INTEL_COLLECTOR_STALE"]
            if previous_state and previous_state != "RUNNING":
                flags.append("INTEL_COLLECTOR_RECONNECTED_AFTER_STALE")
            return state, tuple(flags)
        flags = ()
        if state != "RUNNING":
            flags = (f"INTEL_COLLECTOR_{state}",)
        elif ((previous_state and previous_state != "RUNNING")
              or "INTEL_COLLECTOR_STALE" in previous_flags):
            flags = ("INTEL_COLLECTOR_RECONNECTED",)
        return state, flags
    except FileNotFoundError:
        return "UNKNOWN", ("INTEL_COLLECTOR_STATUS_UNAVAILABLE",)
    except (OSError, ValueError, KeyError, TypeError):
        return "UNKNOWN", ("INTEL_COLLECTOR_STATUS_INVALID",)


def _read_state(path: Path) -> dict:
    if not path.exists():
        return {"day": None, "successful_email_fingerprints": [], "last_email_at": None,
                "email_success_count": 0}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RuntimeError("monitor alert state is unreadable; refusing email to avoid duplicate send") from None
    if not isinstance(value, dict):
        raise RuntimeError("monitor alert state is malformed")
    return value


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    payload = json.dumps(state, sort_keys=True, indent=2) + "\n"
    with temp.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def _persist_observation(output_dir: Path, snapshot: ResearchChartSnapshot,
                         report: MarketObservationReport, report_text: str,
                         chart_bytes: bytes, source: ValidatedMonitorInput) -> tuple[str, Path, Path, Path]:
    report_fingerprint = _digest({
        "snapshot_id": snapshot.snapshot_id,
        "feature_fingerprint": snapshot.feature_fingerprint,
        "report": asdict(report),
        "report_text": report_text,
        "chart_sha256": hashlib.sha256(chart_bytes).hexdigest(),
        "workflow_version": WORKFLOW_VERSION,
    })
    observation_id = _digest({"as_of": source.as_of.isoformat(),
                               "source_data_id": source.source_data_id,
                               "report_fingerprint": report_fingerprint})
    folder = output_dir / source.day.isoformat()
    stem = f"{source.as_of.strftime('%H%M%S')}-{observation_id[:12]}"
    json_path, md_path, png_path = (folder / f"{stem}.json", folder / f"{stem}.md", folder / f"{stem}.png")
    document = {
        "workflow_version": WORKFLOW_VERSION,
        "observation_id": observation_id,
        "report_fingerprint": report_fingerprint,
        "snapshot_id": snapshot.snapshot_id,
        "feature_fingerprint": snapshot.feature_fingerprint,
        "source_data_id": source.source_data_id,
        "as_of": source.as_of.isoformat(),
        "regime": source.regime,
        "quality_flags": sorted(set(snapshot.quality_flags) | set(source.quality_flags)),
        "feature_versions": sorted({event.feature_version for event in snapshot.events}),
        "source_snapshot_fields": dict(source.snapshot_row),
        "events": [asdict(event) for event in snapshot.events],
        "report": asdict(report),
        "chart": png_path.name,
    }
    payloads = ((json_path, (json.dumps(document, sort_keys=True, indent=2, default=str) + "\n").encode()),
                (md_path, report_text.encode("utf-8")), (png_path, chart_bytes))
    for path, payload in payloads:
        if not _atomic_create(path, payload):
            if not path.exists() or path.read_bytes() != payload:
                raise RuntimeError(f"existing observation artifact conflicts: {path.name}")
    return observation_id, json_path, md_path, png_path


def _send_email_once(
    *, state_path: Path, day: date, fingerprint: str, subject: str, body: str,
    chart_path: Path, now: datetime, sender: Callable | None,
) -> str:
    if sender is None:
        return "DISABLED"
    state = _read_state(state_path)
    if state.get("day") != day.isoformat():
        state = {"day": day.isoformat(), "successful_email_fingerprints": [],
                 "last_email_at": None, "email_success_count": 0}
    if fingerprint in state["successful_email_fingerprints"]:
        return "DUPLICATE_SUPPRESSED"
    if state["email_success_count"] >= EMAIL_DAILY_CAP:
        return "DAILY_CAP"
    previous = state.get("last_email_at")
    if previous and now - require_aware(datetime.fromisoformat(previous)) < EMAIL_MIN_INTERVAL:
        return "COOLDOWN"
    result: DeliveryResult = sender(subject, body, ((chart_path.name, chart_path.read_bytes(), "image", "png"),))
    if not result.delivered:
        return "FAILED_" + (result.error or "DELIVERY")
    state["successful_email_fingerprints"].append(fingerprint)
    state["last_email_at"] = now.isoformat()
    state["email_success_count"] += 1
    _save_state(state_path, state)
    return "SENT"


def run_cycle(
    *, data_dir: str | Path, output_dir: str | Path, now: datetime,
    max_snapshot_age: timedelta = MAX_SNAPSHOT_AGE,
    send_email: bool = False,
    email_sender: Callable | None = None,
    candidates: Sequence[ResearchCandidateAnnotation] = (),
) -> MonitorCycleResult:
    """Execute one observation cycle; no loop/task is started by this function."""
    now = require_aware(now)
    data_dir, output_dir = Path(data_dir), Path(output_dir)
    health_path = output_dir / "monitor_health.json"
    attempts_path = output_dir / "monitor_attempts.jsonl"
    lock_path = output_dir / "monitor_cycle.lock"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        _append_jsonl(attempts_path, {"at": now.isoformat(), "status": "FAILED",
                                     "failure": "CYCLE_LOCKED", "workflow_version": WORKFLOW_VERSION})
        return MonitorCycleResult("FAILED", None, None, None, None, "NOT_ATTEMPTED",
                                  str(health_path), "another cycle holds the monitor lock")
    try:
        os.write(fd, json.dumps({"pid": os.getpid(), "started_at": now.isoformat()}).encode())
        os.close(fd)
        fd = None
        previous = _last_attempt(attempts_path)
        previous_at = None
        if previous and previous.get("at"):
            try:
                previous_at = require_aware(datetime.fromisoformat(previous["at"]))
            except (TypeError, ValueError):
                previous_at = None
        gap_seconds = (now - previous_at).total_seconds() if previous_at else None
        observation_gap = (gap_seconds is not None and gap_seconds >
                           EXPECTED_OBSERVATION_INTERVAL.total_seconds() * OBSERVATION_GAP_MULTIPLIER)
        previous_collector = previous.get("collector_state") if previous else None
        previous_flags = previous.get("operational_flags", ()) if previous else ()
        collector_state, collector_flags = _collector_observation(
            ROOT, now, previous_collector, previous_flags)
        if previous and previous.get("status") == "FAILED" and previous.get("failure") == "CYCLE_LOCKED":
            collector_flags = (*collector_flags, "POSSIBLE_MONITOR_RESTART_OR_PRIOR_OVERLAP")
        operational_flags = list(collector_flags)
        day_dir = data_dir / now.date().isoformat()
        source = _load_validated(day_dir, now=now, max_snapshot_age=max_snapshot_age)
        if observation_gap:
            operational_flags.append("OBSERVATION_GAP_OVER_20M")
        if operational_flags:
            source = replace(source, quality_flags=tuple(sorted(
                {*source.quality_flags, *operational_flags})))
        phase = analyze_chart(source.candles, source_data_id=source.source_data_id,
                              as_of=source.as_of)
        snapshot = adapt_phase2_result(phase, source_data_id=source.source_data_id,
                                       as_of=source.as_of,
                                       instrument=source.candles[-1].instrument_key,
                                       timeframe="5m", regime_context=source.regime)
        if source.quality_flags:
            snapshot = replace(snapshot, quality_flags=tuple(sorted(
                {*snapshot.quality_flags, *source.quality_flags})))
        report = build_observation_report(snapshot, source.candles, as_of=source.as_of,
                                          candidates=candidates)
        report_text = render_observation_report(report)
        with tempfile.TemporaryDirectory(prefix="chart-monitor-render-") as temp:
            temporary_png = Path(temp) / "observation.png"
            render_detected_chart(source.candles, temporary_png,
                                  source_data_id=source.source_data_id, as_of=source.as_of,
                                  data_quality_flags=tuple(sorted(
                                      {*source.quality_flags, *snapshot.quality_flags})))
            chart_bytes = temporary_png.read_bytes()
        observation_id, json_path, md_path, png_path = _persist_observation(
            output_dir, snapshot, report, report_text, chart_bytes, source)
        email_status = "DISABLED"
        if send_email:
            email_status = _send_email_once(
                state_path=output_dir / "email_state.json", day=source.day,
                fingerprint=_digest({"report": json_path.read_bytes(),
                                     "chart": hashlib.sha256(chart_bytes).hexdigest()}),
                subject=f"[Research] NIFTY chart observation {source.as_of:%H:%M IST}",
                body=report_text, chart_path=png_path, now=now,
                sender=email_sender or _configured_email_sender(),
            )
        _append_jsonl(attempts_path, {"at": now.isoformat(), "status": "COMPLETE",
                                     "observation_id": observation_id,
                                     "snapshot_id": snapshot.snapshot_id,
                                     "gap_seconds": gap_seconds,
                                     "observation_gap": observation_gap,
                                     "collector_state": collector_state,
                                     "collector_fresh": "INTEL_COLLECTOR_STALE" not in collector_flags,
                                     "operational_flags": operational_flags,
                                     "email_status": email_status,
                                     "workflow_version": WORKFLOW_VERSION})
        degraded = bool(report.warnings) or email_status.startswith("FAILED_")
        _save_health(health_path, now, "HEALTHY_WITH_WARNINGS" if degraded else "HEALTHY",
                     observation_id=observation_id, warning_count=len(report.warnings),
                     email_status=email_status, collector_state=collector_state,
                     observation_gap=observation_gap, gap_seconds=gap_seconds,
                     operational_flags=operational_flags)
        return MonitorCycleResult("COMPLETE", observation_id, source.as_of,
                                  str(md_path), str(png_path), email_status, str(health_path))
    except Exception as error:
        safe_error = (str(error)[:240] if isinstance(error, MonitorInputError)
                      else type(error).__name__)
        if "market_snapshots.csv" in safe_error and "FileNotFoundError" in safe_error:
            safe_error = "MISSING_MARKET_SNAPSHOT: " + safe_error
        try:
            previous = _last_attempt(attempts_path)
            previous_collector = previous.get("collector_state") if previous else None
            previous_flags = previous.get("operational_flags", ()) if previous else ()
            collector_state, collector_flags = _collector_observation(
                ROOT, now, previous_collector, previous_flags)
            if previous and previous.get("status") == "FAILED" and previous.get("failure") == "CYCLE_LOCKED":
                collector_flags = (*collector_flags, "POSSIBLE_MONITOR_RESTART_OR_PRIOR_OVERLAP")
            previous_at = None
            if previous and previous.get("at"):
                try:
                    previous_at = require_aware(datetime.fromisoformat(previous["at"]))
                except (TypeError, ValueError):
                    previous_at = None
            gap_seconds = (now - previous_at).total_seconds() if previous_at else None
            observation_gap = (gap_seconds is not None and gap_seconds >
                               EXPECTED_OBSERVATION_INTERVAL.total_seconds() * OBSERVATION_GAP_MULTIPLIER)
            _append_jsonl(attempts_path, {"at": now.isoformat(), "status": "FAILED",
                                         "failure": safe_error,
                                         "gap_seconds": gap_seconds,
                                         "observation_gap": observation_gap,
                                         "collector_state": collector_state,
                                         "collector_fresh": "INTEL_COLLECTOR_STALE" not in collector_flags,
                                         "operational_flags": list(collector_flags) +
                                         (["OBSERVATION_GAP_OVER_20M"] if observation_gap else []),
                                         "workflow_version": WORKFLOW_VERSION})
            _save_health(health_path, now, "FAILED", failure=safe_error,
                         collector_state=collector_state, observation_gap=observation_gap,
                         gap_seconds=gap_seconds,
                         operational_flags=list(collector_flags) +
                         (["OBSERVATION_GAP_OVER_20M"] if observation_gap else []))
        except OSError:
            pass
        return MonitorCycleResult("FAILED", None, None, None, None, "NOT_ATTEMPTED",
                                  str(health_path), safe_error)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        lock_path.unlink(missing_ok=True)


def _save_health(path: Path, now: datetime, status: str, **values) -> None:
    document = {"workflow_version": WORKFLOW_VERSION, "checked_at": now.isoformat(),
                "status": status, **values}
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(document, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def check_monitor_health(
    output_dir: str | Path, *, now: datetime,
    stale_after: timedelta = timedelta(minutes=20),
) -> MonitorHealth:
    """Read operational health only; never repairs files or restarts the monitor."""
    now = require_aware(now)
    root = Path(output_dir)
    health_path = root / "monitor_health.json"
    attempts_path = root / "monitor_attempts.jsonl"
    lock_path = root / "monitor_cycle.lock"
    warnings = []
    last_at = None
    last_status = "NO_ATTEMPTS"
    if lock_path.exists():
        warnings.append("CYCLE_LOCK_PRESENT")
    try:
        health = json.loads(health_path.read_text(encoding="utf-8"))
        last_at = require_aware(datetime.fromisoformat(health["checked_at"]))
        last_status = str(health["status"])
        if last_at > now:
            warnings.append("HEALTH_TIMESTAMP_FUTURE_DATED")
        elif now - last_at > stale_after:
            warnings.append("MONITOR_HEALTH_STALE")
        if last_status == "FAILED":
            warnings.append("LAST_CYCLE_FAILED")
    except FileNotFoundError:
        warnings.append("HEALTH_RECORD_MISSING")
    except (OSError, ValueError, KeyError, TypeError):
        warnings.append("HEALTH_RECORD_MALFORMED")
    if attempts_path.exists():
        try:
            lines = attempts_path.read_text(encoding="utf-8").splitlines()
            last_attempt = json.loads(lines[-1]) if lines else None
            if last_attempt:
                attempt_at = require_aware(datetime.fromisoformat(last_attempt["at"]))
                if last_at is None or attempt_at > last_at:
                    last_at = attempt_at
                    last_status = str(last_attempt.get("status", "UNKNOWN"))
                if last_status == "FAILED":
                    warnings.append("LAST_CYCLE_FAILED")
                if attempt_at > now:
                    warnings.append("ATTEMPT_TIMESTAMP_FUTURE_DATED")
                elif now - attempt_at > stale_after:
                    warnings.append("MONITOR_ATTEMPT_STALE")
        except (OSError, ValueError, KeyError, TypeError):
            warnings.append("ATTEMPT_LEDGER_MALFORMED")
    status = "HEALTHY" if not warnings else "DEGRADED"
    age = (now - last_at).total_seconds() if last_at is not None else None
    return MonitorHealth(status, now, last_at, last_status, age, lock_path.exists(),
                         tuple(sorted(set(warnings))))


def _configured_email_sender() -> Callable:
    settings = load_settings()
    notifier = EmailNotifier(settings.alerts)

    def send(subject, body, attachments):
        return notifier.send(subject, body, attachments)

    return send


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--output-dir", type=Path,
                        default=Path("research/reports/chart_shadow_monitor"))
    parser.add_argument("--now", help="explicit aware timestamp for tests/replay")
    parser.add_argument("--send-email", action="store_true",
                        help="send one deduplicated informational email; disabled by default")
    parser.add_argument("--health-only", action="store_true",
                        help="read monitor health and exit without resolving market inputs")
    args = parser.parse_args(argv)
    if not args.data_dir.is_absolute():
        args.data_dir = ROOT / args.data_dir
    if not args.output_dir.is_absolute():
        args.output_dir = ROOT / args.output_dir
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(IST)
    if args.health_only:
        print(json.dumps(asdict(check_monitor_health(args.output_dir, now=now)),
                         sort_keys=True, default=str))
        return 0
    result = run_cycle(data_dir=args.data_dir, output_dir=args.output_dir, now=now,
                       send_email=args.send_email)
    print(json.dumps(asdict(result), sort_keys=True, default=str))
    return 0 if result.status == "COMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
