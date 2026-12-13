"""Engine stabilization 2026-10-22 (docs/END_TO_END_ENGINE_STABILIZATION.md).

Synthetic fixtures only: temporary data folders, fake SMTP and AI, no provider
calls. "strict" is the default (deployed) policy; "recoverable" is the paper-only
candidate that needs owner approval before activation.
"""
from dataclasses import replace
from datetime import timedelta
import json
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import app.alerts.outbox as outbox_module
from app.alerts.base import DeliveryResult
from app.alerts.outbox import OutboxAlerts
from app.config.settings import ConfigurationError, load_settings
from app.engine.live_safety import BoundedAnalyzer, LiveSafety
from app.engine.runner import Runner
from app.market_data.models import AIDecision, Candidate, Candle, Decision, FeedState, Tick
from app.storage.bounded_journal import BoundedJournal
from app.utils.deadline_lane import DeadlineLane
from tests.test_engine import UNDERLYING, inputs_for, make_engine, settings_for, uptrend_candles
from tests.test_oct21_incident_safety import eventually, live_runner


def email(send=None):
    notifier = Mock()
    notifier.name, notifier.last_error = "email", ""
    notifier.configured.return_value = notifier.healthy.return_value = True
    notifier.send.side_effect = send or (lambda s, b: DeliveryResult("email", True, 1))
    return notifier


def policy_settings(tmp_path, policy):
    settings = settings_for(tmp_path)
    return replace(settings, paper_entry_policy=policy,
                   alerts=replace(settings.alerts, require_remote=True))


def records(root):
    # The outbox's own reader retries the Windows lock taken by os.replace.
    from app.alerts.outbox import _read
    return [_read(p) for p in root.glob("*.json")]


# ------------------------------------------------------------------ settings
def test_policy_defaults_to_strict_and_only_accepts_known_values(tmp_path):
    assert settings_for(tmp_path).paper_entry_policy == "strict"
    env = tmp_path / ".env"
    env.write_text("PAPER_ENTRY_POLICY=recoverable\n", encoding="utf-8")
    assert load_settings(env_file=env, environ={}).paper_entry_policy == "recoverable"
    env.write_text("PAPER_ENTRY_POLICY=off\n", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_settings(env_file=env, environ={})


# ------------------------------------------------------------- lane recovery
def test_lane_fault_is_sticky_under_strict_and_recovers_only_when_verified():
    lane = DeadlineLane("t", capacity=4)
    gate = threading.Event()
    try:
        assert lane.call(lambda: gate.wait(5), .02, False, critical=True) is False
        assert lane.fault == "DEADLINE_EXCEEDED"
        assert lane.current_fault(None) == "DEADLINE_EXCEEDED"
        assert lane.current_fault(0.0) == "DEADLINE_EXCEEDED"      # job still stuck: not idle
        gate.set()
        eventually(lane.idle)
        # The stuck job then completed successfully: the I/O works again. That is
        # verified recovery, but only once the window has passed.
        assert lane.current_fault(60.0) == "DEADLINE_EXCEEDED"
        assert lane.current_fault(0.0) == ""
        assert lane.call(lambda: True, 1, False, critical=True) is True
        assert lane.current_fault(0.0) == ""
        assert lane.fault == "DEADLINE_EXCEEDED"                   # the record stays sticky
        assert lane.current_fault(None) == "DEADLINE_EXCEEDED"
    finally:
        gate.set()
        lane.close(1)


def test_lane_late_success_of_the_faulted_job_alone_does_not_clear_without_window():
    lane = DeadlineLane("t2", capacity=4)
    try:
        lane.fault = "IO_FAILED"
        assert lane.current_fault(0.0) == "IO_FAILED"              # no success since the fault
        assert lane.call(lambda: False, 1, False, critical=True) is False
        assert lane.current_fault(0.0) == "IO_FAILED"              # a failing job is not recovery
    finally:
        lane.close(1)


def test_journal_health_recovers_but_persistence_emergency_stays(tmp_path):
    engine, _, journal = make_engine(tmp_path)
    strict, recoverable = BoundedJournal(journal), BoundedJournal(journal, recovery=0.05)
    try:
        for bounded in (strict, recoverable):
            bounded.healthy = False                                # e.g. a 0.1 s deadline miss
            assert not bounded.healthy
            assert bounded.store.append_one("position_updates.csv",
                                            ("2026-09-28T10:00:00+05:30", 24500.0, 100.0)) is True
        time.sleep(.1)
        assert not strict.healthy and not strict.store.recently_healthy
        assert recoverable.healthy and recoverable.store.recently_healthy
        recoverable.emergency = "POSITION_PERSISTENCE_FAILED"
        time.sleep(.1)
        assert not recoverable.healthy
    finally:
        strict.close(2)
        recoverable.close(2)


# ----------------------------------------------------------- durable intent
def held_entry(box, subject="ENTRY CALL SETUP - NIFTY", body="paper entry"):
    box._dispatch_local.entry = True
    try:
        return box._dispatch(subject, body)
    finally:
        box._dispatch_local.entry = False


def test_recoverable_entry_intent_is_held_until_released(tmp_path):
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "recoverable"))
    sent = []
    engine.alerts.notifiers = [email(lambda s, b: (sent.append(s), DeliveryResult("email", True, 1))[1])]
    # recovery=0: a transient storage-lane miss under test load clears once verified.
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox", policy="recoverable", recovery=0)
    try:
        assert held_entry(box) is True
        assert [r["state"] for r in records(box.root)] == ["HELD"]
        time.sleep(.5)
        assert sent == []                                          # never sent before release
        assert box.release_entry()
        eventually(lambda: sent == ["ENTRY CALL SETUP - NIFTY"])
        eventually(lambda: [r["state"] for r in records(box.root)] == ["DELIVERED"])
        eventually(box.healthy)
    finally:
        box.close()


def test_recoverable_withdrawn_intent_is_never_sent(tmp_path):
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "recoverable"))
    send = Mock(side_effect=lambda s, b: DeliveryResult("email", True, 1))
    engine.alerts.notifiers = [email(send)]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox", policy="recoverable", recovery=60)
    try:
        assert held_entry(box) is True
        assert box.withdraw_entry()
        eventually(lambda: [r["state"] for r in records(box.root)] == ["WITHDRAWN"])
        time.sleep(.4)
        send.assert_not_called()
    finally:
        box.close()


def test_recoverable_entry_does_not_wait_for_smtp(tmp_path):
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "recoverable"))
    engine.alerts.notifiers = [email(lambda s, b: (time.sleep(3), DeliveryResult("email", True, 1))[1])]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox", policy="recoverable", recovery=60)
    try:
        started = time.monotonic()
        assert held_entry(box) is True
        assert time.monotonic() - started < 1.0
    finally:
        box.close()


def test_strict_entry_still_requires_a_remote_receipt(tmp_path):
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "strict"))
    engine.alerts.notifiers = [email(lambda s, b: (time.sleep(2), DeliveryResult("email", True, 1))[1])]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    try:
        assert held_entry(box) is False                            # no receipt within 0.5 s
    finally:
        box.close()


def test_released_entry_notice_sent_late_is_labelled_delayed(tmp_path):
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "recoverable"))
    sent = []
    engine.alerts.notifiers = [email(lambda s, b: (sent.append((s, b)), DeliveryResult("email", True, 1))[1])]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox", policy="recoverable", recovery=60)
    try:
        assert held_entry(box) is True
        path = next(box.root.glob("*.json"))
        doc = json.loads(path.read_text())
        doc["created_at"] -= 90                                    # SMTP backlog after the intent
        path.write_text(json.dumps(doc))
        box.release_entry()
        eventually(lambda: bool(sent))
        subject, body = sent[0]
        assert subject.startswith("[DELAYED ") and "ENTRY CALL SETUP" in subject
        assert "delayed" in body
    finally:
        box.close()


def test_undelivered_entry_notice_backlog_closes_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox_module, "ENTRY_BACKLOG_SECONDS", .2)
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "recoverable"))
    gate = threading.Event()
    engine.alerts.notifiers = [email(lambda s, b: (gate.wait(10), DeliveryResult("email", True, 1))[1])]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox", policy="recoverable", recovery=60)
    try:
        assert held_entry(box) is True
        box.release_entry()
        # Wait for the backlog itself (under load the outbox can be unhealthy for
        # another reason first), then require that it closes entries.
        eventually(lambda: box.status()["entry_backlog"] == 1)
        assert not box.healthy()
        gate.set()
        eventually(box.healthy)
    finally:
        gate.set()
        box.close()


def test_delivery_failure_recovers_after_a_later_success_only_under_recoverable(tmp_path):
    outcomes = iter([False, True])
    def send(s, b):
        return DeliveryResult("email", next(outcomes, True), 1)
    for policy in ("strict", "recoverable"):
        engine, _, _ = make_engine(tmp_path / policy, settings=policy_settings(tmp_path / policy, policy))
        outcomes = iter([False, True])
        engine.alerts.notifiers = [email(send)]
        box = OutboxAlerts(engine.alerts, tmp_path / policy / "outbox", policy=policy, recovery=.05)
        try:
            box.notify("OPS one", "fails")
            eventually(lambda: box.fault == "DELIVERY_FAILED")
            assert not box.healthy()
            box.notify("OPS two", "succeeds")
            eventually(lambda: box.last_delivered_at is not None)
            time.sleep(.1)
            assert box.healthy() is (policy == "recoverable"), policy
        finally:
            box.close()


def test_restart_ambiguity_stays_sticky_under_recoverable(tmp_path):
    engine, _, _ = make_engine(tmp_path, settings=policy_settings(tmp_path, "recoverable"))
    engine.alerts.notifiers = [email()]
    root = tmp_path / "outbox"
    root.mkdir()
    (root / "x.json").write_text(json.dumps({"id": "x", "subject": "s", "body": "b", "state": "SENDING",
                                             "created_at": time.time()}))
    box = OutboxAlerts(engine.alerts, root, policy="recoverable", recovery=0)
    try:
        eventually(lambda: box.fault == "AMBIGUOUS_DELIVERY_AFTER_RESTART")
        time.sleep(.2)
        assert not box.healthy()
    finally:
        box.close()


# --------------------------------------------------------------------- PR01
def test_pr01_refused_setup_is_never_sent_after_late_persistence(tmp_path):
    """Codex PR01 scenario, stronger invariant: nothing is sent, the intent is WITHDRAWN."""
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    sent = []
    engine.alerts.notifiers = [email(lambda s, b: (sent.append(s), DeliveryResult("email", True, 1))[1])]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    engine.alerts = box
    gate = threading.Event()
    try:
        assert box.io.call(lambda: gate.wait(10), .01, False) is False
        result = engine.run_cycle(inputs_for(uptrend_candles()))
        assert result.decision is Decision.NO_TRADE and engine.position is None
        gate.set()
        eventually(lambda: any(r["state"] == "WITHDRAWN" for r in records(box.root)))
        time.sleep(.5)
        assert sent == []
    finally:
        gate.set()
        box.close()


def test_pr01_setup_already_sending_gets_a_correction_notice(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.alerts.settings = replace(engine.settings, alerts=replace(engine.settings.alerts, require_remote=True))
    gate, sent = threading.Event(), []
    engine.alerts.notifiers = [email(lambda s, b: (gate.wait(10), sent.append(s), DeliveryResult("email", True, 1))[2])]
    box = OutboxAlerts(engine.alerts, tmp_path / "outbox")
    engine.alerts = box
    try:
        result = engine.run_cycle(inputs_for(uptrend_candles()))
        assert result.decision is Decision.NO_TRADE and engine.position is None
        eventually(lambda: any(r.get("corrects") for r in records(box.root)))
        gate.set()
        eventually(lambda: any(s.startswith("OPS: paper trade NOT opened") for s in sent))
    finally:
        gate.set()
        box.close()


# ----------------------------------------------------------------------- AI
def slow_ai(delay):
    return NS(analyse=lambda *_: (time.sleep(delay), AIDecision(available=True, raw_valid=True))[1],
              available=lambda: True)


ACTIONABLE, DIAGNOSTIC = NS(candidate=Candidate.CALL_CANDIDATE), NS(candidate=Candidate.NO_TRADE)


def test_strict_ai_latches_on_any_deadline_miss_including_diagnostic():
    bounded = BoundedAnalyzer(slow_ai(.3), .05)
    try:
        assert not bounded.analyse(None, DIAGNOSTIC).available
        eventually(bounded.lane.idle)
        assert not bounded.available()
    finally:
        bounded.close()


def test_recoverable_diagnostic_miss_does_not_close_entries():
    bounded = BoundedAnalyzer(slow_ai(.3), .05, policy="recoverable")
    try:
        assert not bounded.analyse(None, DIAGNOSTIC).available
        eventually(bounded.lane.idle)
        assert bounded.available() and bounded.health() == "DEGRADED"
        bounded.target = slow_ai(0)
        assert bounded.analyse(None, ACTIONABLE).available        # next entry review approved on time
    finally:
        bounded.close()


def test_recoverable_actionable_miss_refuses_that_entry_and_three_latch():
    bounded = BoundedAnalyzer(slow_ai(.2), .05, policy="recoverable")
    try:
        for attempt in range(3):
            eventually(bounded.lane.idle)
            decision = bounded.analyse(None, ACTIONABLE)
            assert not decision.available                          # that entry has no approval
            assert bounded.available() is (attempt < 2)
        assert bounded.latch == "AI_ACTIONABLE_DEADLINE_MISSES" and bounded.health() == "LATCHED"
        eventually(bounded.lane.idle)
        bounded.target = slow_ai(0)
        assert not bounded.analyse(None, ACTIONABLE).available    # latched for the run
    finally:
        bounded.close()


def test_recoverable_one_outstanding_request_and_late_answer_discarded():
    release = threading.Event()
    late = AIDecision(available=True, raw_valid=True)
    target = NS(analyse=lambda *_: (release.wait(5), late)[1], available=lambda: True)
    bounded = BoundedAnalyzer(target, .05, policy="recoverable")
    try:
        first = bounded.analyse(None, ACTIONABLE)
        assert first is not late and not first.available
        second = bounded.analyse(None, ACTIONABLE)
        assert second.error == "AI_PREVIOUS_REVIEW_STILL_RUNNING" and not second.available
        assert bounded.lane.queue.qsize() == 0                     # nothing queued behind it
        release.set()
        eventually(bounded.lane.idle)
    finally:
        release.set()
        bounded.close()


def test_recoverable_provider_halt_still_wins():
    target = NS(analyse=lambda *_: AIDecision(available=True, raw_valid=True), available=lambda: False)
    bounded = BoundedAnalyzer(target, 1, policy="recoverable")
    try:
        assert not bounded.available() and bounded.health() == "UNAVAILABLE"
    finally:
        bounded.close()


# --------------------------------------------------- live gate, end to end
def flat_runner(tmp_path, monkeypatch, policy, smtp_delay):
    engine, _, journal = make_engine(tmp_path, settings=policy_settings(tmp_path, policy))
    sent = []
    engine.alerts.notifiers = [email(lambda s, b: (time.sleep(smtp_delay), sent.append((time.monotonic(), s)),
                                                   DeliveryResult("email", True, 1))[2])]
    candles = uptrend_candles()
    inputs = inputs_for(candles)
    runner = Runner(engine.settings)
    runner.engine, runner.risk, runner.journal = engine, engine.risk, journal
    runner.store, runner.alerts, runner.analyzer = journal.store, engine.alerts, engine.analyzer
    runner.feed = NS(state=FeedState.CONNECTED)
    now = [inputs.now + timedelta(seconds=1)]
    monkeypatch.setattr("app.engine.runner.now_ist", lambda: now[0])
    monkeypatch.setattr("app.engine.live_safety.now_ist", lambda: now[0])
    close = candles[-1].close
    minute = [Candle(UNDERLYING, inputs.now - timedelta(minutes=i), 1, close, close + 1, close - 1, close, 0, closed=True)
              for i in range(6, 0, -1)]
    runner.state.seed_candles(minute, [])
    runner.state.on_tick(Tick(engine.settings.instruments.underlying_key, now[0], close))
    safety = LiveSafety(runner, interval=.05)
    eventually(lambda: safety.status()["monitoring"] == "FLAT")
    return runner, safety, sent, inputs


def test_recoverable_live_entry_opens_without_waiting_for_slow_smtp(tmp_path, monkeypatch):
    runner, safety, sent, inputs = flat_runner(tmp_path, monkeypatch, "recoverable", smtp_delay=2.0)
    try:
        started = time.monotonic()
        result = runner.engine.run_cycle(inputs)
        opened_at = time.monotonic()
        assert result.decision in (Decision.BUY_CALL_ALERT, Decision.BUY_PUT_ALERT), result.notes
        assert runner.engine.position is not None and runner.engine.position.is_open
        assert opened_at - started < 1.5
        eventually(lambda: len(sent) == 1, timeout=6)
        assert sent[0][0] > opened_at and "SETUP" in sent[0][1].upper()
        root = runner.settings.storage.data_path() / "alert_outbox"
        eventually(lambda: [r["state"] for r in records(root)] == ["DELIVERED"])
        assert [t["persistence"] for t in runner.journal.transitions.values()] == ["DURABLE"]
    finally:
        safety.close()


def test_strict_live_entry_with_slow_smtp_is_refused_and_not_announced(tmp_path, monkeypatch):
    runner, safety, sent, inputs = flat_runner(tmp_path, monkeypatch, "strict", smtp_delay=2.0)
    try:
        result = runner.engine.run_cycle(inputs)
        assert runner.engine.position is None
        assert result.decision is Decision.NO_TRADE and any("alert not sent" in n for n in result.notes)
        eventually(lambda: bool(sent), timeout=6)
        # GATE-1 as deployed: the setup email went out, so a correction follows.
        eventually(lambda: any(s.startswith("OPS: paper trade NOT opened") for _, s in sent), timeout=8)
    finally:
        safety.close()


def test_entry_gate_self_lock_contention(tmp_path, monkeypatch):
    for policy in ("strict", "recoverable"):
        runner, safety, _, inputs = flat_runner(tmp_path / policy, monkeypatch, policy, smtp_delay=0)
        try:
            snapshot = runner.engine.build_snapshot(inputs)
            with runner.engine.position_lock:
                eventually(lambda: safety.reason == "POSITION_LOCK_BUSY")
                blocks = safety.entry_blocks(snapshot)
            assert ("POSITION_LOCK_BUSY" in blocks) is (policy == "strict"), (policy, blocks)
            # Another thread holding the lock is still a refusal under both policies.
            holder = threading.Event()
            done = threading.Event()
            def hold():
                with runner.engine.position_lock:
                    holder.set()
                    done.wait(2)
            thread = threading.Thread(target=hold)
            thread.start()
            holder.wait(1)
            eventually(lambda: safety.reason == "POSITION_LOCK_BUSY")
            assert "POSITION_LOCK_BUSY" in safety.entry_blocks(snapshot)
            done.set()
            thread.join(2)
        finally:
            safety.close()


def test_gap_while_flat_holds_entries_under_recoverable_and_latches_under_strict(tmp_path, monkeypatch):
    for policy in ("strict", "recoverable"):
        runner, safety, _, inputs = flat_runner(tmp_path / policy, monkeypatch, policy, smtp_delay=0)
        try:
            with runner.engine.position_lock:
                time.sleep(2.3)                                    # risk worker starved > 2 s
            eventually(lambda: safety.gaps)
            snapshot = runner.engine.build_snapshot(inputs)
            eventually(lambda: safety.reason == "OK")
            blocks = safety.entry_blocks(snapshot)
            if policy == "strict":
                assert safety.latched == "POSITION_MONITOR_GAP_REQUIRES_REVIEW"
            else:
                assert not safety.latched and "POSITION_MONITOR_GAP_RECENT" in blocks
                assert safety.status()["healthy"]
        finally:
            safety.close()


def test_gap_with_an_open_position_still_latches_under_recoverable(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    runner.settings = replace(runner.settings, paper_entry_policy="recoverable")
    safety = LiveSafety(runner, interval=.05)
    try:
        eventually(lambda: safety.checked > 2)
        with runner.engine.position_lock:
            time.sleep(2.3)
        eventually(lambda: safety.latched == "POSITION_MONITOR_GAP_REQUIRES_REVIEW")
    finally:
        safety.close()


# ------------------------------------------------------ next-day marker
@pytest.mark.parametrize("exposure,blocked", [(False, False), (True, True), (None, True)])
def test_next_day_block_only_for_unresolved_exposure(tmp_path, monkeypatch, exposure, blocked):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    runner.engine.position = None
    marker = runner.settings.storage.data_path() / "safety_session.json"
    doc = {"state": "UNRESOLVED", "started_at": (now[0] - timedelta(days=1)).isoformat(),
           "reasons": ["JOURNAL_NOT_DRAINED"]}
    if exposure is not None:
        doc["exposure_unresolved"] = exposure
    marker.write_text(json.dumps(doc))
    safety = LiveSafety(runner, interval=.05)
    try:
        assert ("PRIOR_SESSION_UNRESOLVED" in safety.startup_blocks) is blocked
    finally:
        safety.close()


def test_close_records_exposure_separately_from_historical_lane_faults(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    runner.engine.position = None
    safety = LiveSafety(runner, interval=.05)
    safety.runner.journal.lane.fault = "DEADLINE_EXCEEDED"         # transient, fully drained later
    assert not safety.close()
    marker = json.loads((runner.settings.storage.data_path() / "safety_session.json").read_text())
    assert marker["state"] == "UNRESOLVED" and marker["exposure_unresolved"] is False


# ------------------------------------------------ restored-position context
def test_restored_position_context_is_built_from_a_fresh_tick(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    inputs = runner.engine.last_snapshot
    runner.engine.last_snapshot = None
    fresh_inputs = inputs_for(uptrend_candles())
    monkeypatch.setattr(runner, "build_inputs", lambda moment: replace(fresh_inputs, now=moment))
    safety = LiveSafety(runner, interval=.05)
    try:
        eventually(lambda: safety.reason == "POSITION_CONTEXT_MISSING_STOPS_NOT_EVALUATED")
        position = runner.engine.position
        quotes(position.entry_spot, position.entry_premium)
        runner._prime_position_context(now[0])
        assert runner.engine.last_snapshot is not None
        eventually(lambda: safety.restored_position_id is None)
        quotes(position.plan.stop - 10, 1)
        eventually(lambda: runner.engine.position is None)
    finally:
        safety.close()


def test_restored_context_is_not_built_from_a_stale_tick(tmp_path, monkeypatch):
    runner, now, quotes = live_runner(tmp_path, monkeypatch)
    runner.engine.last_snapshot = None
    called = []
    monkeypatch.setattr(runner, "build_inputs", lambda moment: called.append(moment))
    now[0] = now[0] + timedelta(seconds=120)                       # the only tick is 120 s old
    runner._prime_position_context(now[0])
    assert runner.engine.last_snapshot is None and called == []


# ------------------------------------------------ 22 Oct incident, end to end
def test_oct22_transient_io_faults_close_entries_all_day_only_under_strict(tmp_path, monkeypatch):
    """22 Oct 09:06: a memory-pressure freeze made the journal, outbox-storage and
    log-sink deadlines miss once, before the open. Strict: entries closed all day
    ('data directory is not writable', 'required remote alert delivery is
    unavailable'). Recoverable: closed until verified recovery, then open."""
    monkeypatch.setattr("app.engine.live_safety.RECOVERY_SECONDS", .3)
    for policy in ("strict", "recoverable"):
        runner, safety, _, inputs = flat_runner(tmp_path / policy, monkeypatch, policy, smtp_delay=0)
        try:
            snapshot = runner.engine.build_snapshot(inputs)
            assert safety.entry_blocks(snapshot) == []
            gate = threading.Event()
            runner.journal.lane.call(lambda: gate.wait(.5), .02, False, critical=True)   # journal miss
            runner.alerts.io.call(lambda: gate.wait(.5), .02, False, critical=True)      # outbox storage miss
            safety.logging.fault = "LOG_HANDLER_DEADLINE"                                 # log sink miss
            assert "CRITICAL_IO_UNHEALTHY" in safety.entry_blocks(snapshot)
            assert not runner.journal.healthy and not runner.alerts.healthy()
            gate.set()
            # Later work completes normally (the engine journals every cycle).
            eventually(runner.journal.lane.idle)
            assert runner.journal.store.append_one("position_updates.csv",
                                                   ("2026-09-28T11:31:00+05:30", 24500.0, 100.0)) is True
            runner.alerts.notify("OPS later", "delivered")
            import logging
            logging.getLogger("stabilization-test").warning("log sink writes again")
            time.sleep(.6)
            blocks = safety.entry_blocks(snapshot)
            if policy == "strict":
                assert "CRITICAL_IO_UNHEALTHY" in blocks
                assert not runner.journal.healthy and not runner.alerts.healthy()
            else:
                assert "CRITICAL_IO_UNHEALTHY" not in blocks, (blocks, safety.status())
                assert runner.journal.healthy and runner.alerts.healthy()
        finally:
            safety.close()
