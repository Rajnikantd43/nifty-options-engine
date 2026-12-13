"""Timed failure-injection drill for the 21 Oct reliability envelope (recovery, Claude).

Synthetic fixtures only (tests.test_engine / tests.test_oct21_incident_safety); no
network, no email, no broker, nothing under protected history. Real wall-clock
delays: 120 s email, 120 s AI, 120 s blocked disk, staggered so each injection's
"time until the next position-risk check" is measured separately.

    python -m research.oct21_recovery_drill            (about 3 minutes)

Writes data/research/oct21_incident_remediation/recovery-drill-<UTC stamp>.json.
"""
import json
import sys
import tempfile
import threading
import time
from datetime import timedelta, datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402  (MonkeyPatch only)

from app.alerts.base import DeliveryResult  # noqa: E402
from app.engine.live_safety import LiveSafety  # noqa: E402
from app.market_data.models import AIDecision, FeedState  # noqa: E402
from tests.test_oct21_incident_safety import live_runner  # noqa: E402

DELAY = 120.0


class CheckClock:
    """Records the wall time of every completed position-risk check."""

    def __init__(self, safety):
        self.times = []
        original = safety.runner.monitor_position

        def monitored():
            original()
            self.times.append(time.monotonic())
        safety.runner.monitor_position = monitored

    def next_after(self, t):
        later = [x for x in self.times if x > t]
        return later[0] - t if later else None

    def max_gap(self, start, end):
        window = [x for x in self.times if start <= x <= end]
        return max((b - a for a, b in zip(window, window[1:])), default=None)


def staggered_delays(tmp):
    mp = pytest.MonkeyPatch()
    try:
        runner, now, quotes = live_runner(Path(tmp), mp)
        position = runner.engine.position
        done = {}

        def slow(name, value):
            t = time.monotonic()
            time.sleep(DELAY)
            done[name] = time.monotonic() - t
            return value
        email = Mock()
        email.name, email.last_error = "email", ""
        email.configured.return_value = email.healthy.return_value = True
        email.send.side_effect = lambda *_: slow("email", DeliveryResult("email", True, 1))
        runner.alerts.notifiers = [email]
        runner.analyzer = NS(available=lambda: True,
                             analyse=lambda *_: slow("ai", AIDecision(available=True, raw_valid=True)))
        safety = LiveSafety(runner, interval=.2)            # production interval
        clock = CheckClock(safety)
        base, t0 = now[0], time.monotonic()
        caller = {}
        injected = {}
        exit_at = detected = None

        def tick():
            now[0] = base + timedelta(seconds=time.monotonic() - t0)
            breach = exit_at is not None
            quotes(position.plan.stop - 10 if breach else position.entry_spot, 1 if breach else position.entry_premium)

        while time.monotonic() - t0 < 40 + DELAY + 5:
            elapsed = time.monotonic() - t0
            tick()
            if "email" not in injected:
                injected["email"] = time.monotonic()
                s = time.monotonic()
                runner.alerts.notify("OPS drill email", "synthetic")      # SMTP stuck for 120 s
                caller["email_notify_returned_s"] = time.monotonic() - s
            if elapsed >= 20 and "ai" not in injected:
                injected["ai"] = time.monotonic()
                s = time.monotonic()
                result = runner.analyzer.analyse(None, None)              # provider stuck for 120 s
                caller["ai_analyse_returned_s"] = time.monotonic() - s
                caller["ai_result_available"] = result.available
            if elapsed >= 40 and "disk" not in injected:
                injected["disk"] = time.monotonic()
                s = time.monotonic()
                runner.journal.lane.call(lambda: slow("disk", True), .1, False)   # disk write stuck 120 s
                caller["journal_write_returned_s"] = time.monotonic() - s
            if elapsed >= 100 and exit_at is None:
                exit_at = time.monotonic()                                # stop breached while all three stuck
            if exit_at and detected is None and runner.engine.position is None:
                detected = time.monotonic() - exit_at
            time.sleep(.05)
        end = time.monotonic()
        queued_after = runner.journal.lane.queue.qsize()
        out = {
            "injected_delay_seconds": {k: round(v, 1) for k, v in done.items()},
            "caller_return_seconds": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in caller.items()},
            "time_to_next_risk_check_after_injection_s": {k: round(clock.next_after(t), 3) for k, t in injected.items()},
            "max_gap_between_risk_checks_s": round(clock.max_gap(t0, end), 3),
            "risk_checks": len(clock.times),
            "stop_detection_seconds_with_all_three_stuck": round(detected, 3) if detected is not None else None,
            "position_closed": runner.engine.position is None and len(runner.engine.closed_positions) == 1,
            "journal_queue_after_disk_unblocked": queued_after,
            "journal_dropped": runner.journal.lane.dropped,
            "entries_blocked_reasons": safety.entry_blocks(runner.engine.last_snapshot),
            "alert_fault": runner.alerts.fault,
        }
        clean = safety.close()
        out["close_clean"] = clean
        out["marker_state"] = json.loads(safety.marker.read_text())["state"]
        return out
    finally:
        mp.undo()


def disconnect_and_saturation(tmp):
    mp = pytest.MonkeyPatch()
    try:
        runner, now, quotes = live_runner(Path(tmp), mp)
        position = runner.engine.position
        safety = LiveSafety(runner, interval=.2)
        clock = CheckClock(safety)
        out = {}
        # Feed disconnect with a stop breach: preserved, no stale fill; exit once reconnected.
        runner.feed.state = FeedState.DISCONNECTED
        quotes(position.plan.stop - 10, 1)
        time.sleep(2)
        out["disconnect_position_still_open"] = runner.engine.position is position and position.is_open
        out["disconnect_reason"] = safety.reason
        out["disconnect_status_healthy"] = safety.status()["healthy"]
        minute_before = len(runner.state.closed_candles_1m())
        t = time.monotonic()
        runner.feed.state = FeedState.CONNECTED
        quotes(position.plan.stop - 10, 1)
        while runner.engine.position is not None and time.monotonic() - t < 5:
            time.sleep(.01)
        out["exit_after_reconnect_seconds"] = round(time.monotonic() - t, 3)
        out["minute_bars_added_by_reconnect"] = len(runner.state.closed_candles_1m()) - minute_before
        out["entry_blocks_after_reconnect"] = safety.entry_blocks(runner.engine.last_snapshot)
        # Queue saturation: a tiny journal queue, worker stuck; risk checks must keep their cadence.
        from app.utils.deadline_lane import DeadlineLane
        gate = threading.Event()
        small = DeadlineLane("ordered-journal-drill", capacity=4)
        runner.journal.lane = small
        runner.journal.store.lane = small
        small.call(lambda: gate.wait(60), .02, False)
        s = time.monotonic()
        for i in range(10):
            runner.journal.store.append_one("position_updates.csv", (f"t{i}", 1, 1))
        out["saturation_writer_total_seconds_10_writes"] = round(time.monotonic() - s, 3)
        t = time.monotonic()
        time.sleep(3)
        out["saturation_max_gap_between_risk_checks_s"] = round(clock.max_gap(t, time.monotonic()), 3)
        out["saturation_status"] = small.status()
        gate.set()
        out["close_clean"] = safety.close()
        # Restart same day refuses (possible open position); next day starts with the marker archived.
        try:
            LiveSafety(runner)
            out["same_day_restart"] = "STARTED"
        except Exception as error:
            out["same_day_restart"] = f"REFUSED: {error}"
        now[0] = now[0] + timedelta(days=1)
        nxt = LiveSafety(runner)
        out["next_day_restart_prior_session"] = nxt.prior_session
        nxt.close()
        return out
    finally:
        mp.undo()


def main():
    started = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        result = {"started_utc": started.isoformat(timespec="seconds"),
                  "scope": "synthetic fixtures; real wall-clock delays; no network/email/broker; "
                           "not an OS freeze or market-hours acceptance test",
                  "staggered_120s_delays": staggered_delays(a),
                  "disconnect_saturation_restart": disconnect_and_saturation(b)}
    folder = ROOT / "data" / "research" / "oct21_incident_remediation"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"recovery-drill-{started:%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    print(json.dumps(result, indent=1, default=str))
    print(f"written {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
