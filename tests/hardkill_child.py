"""Hard-kill harness for the paper entry transaction protocol (not a test module).

`python -m tests.hardkill_child <data_root> <kill_point>` builds a synthetic
recoverable-policy engine on <data_root>, attempts one paper entry, and
terminates itself with os._exit(9) (no cleanup, no flush, no close) at the
named point. `build()` is shared with the restart side in
tests/test_transaction_protocol.py. Synthetic fixtures only; no network.
"""
from dataclasses import replace
from datetime import timedelta
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from app.alerts.base import DeliveryResult
from app.engine.live_safety import LiveSafety
from app.engine.runner import Runner
from app.market_data.models import Candle, FeedState, Tick
from app.storage.journal import recover
from tests.test_engine import UNDERLYING, inputs_for, make_engine, settings_for, uptrend_candles

KILL_POINTS = ("after_intent", "before_open_write", "between_state_and_row",
               "after_commit_before_release", "mid_send", "after_report")


class FileNotifier:
    """Fake SMTP: every delivered subject is appended and fsync'd to sent.txt."""
    name, last_error = "email", ""

    def __init__(self, path, hang=False):
        self.path, self.hang = Path(path), hang

    def configured(self):
        return True

    def healthy(self):
        return True

    def send(self, subject, body):
        if self.hang:
            time.sleep(3600)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(subject.replace("\n", " ") + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return DeliveryResult("email", True, 1)


def sent_subjects(root):
    path = Path(root) / "sent.txt"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def build(root, offset_seconds, mp, restore=False, hang=False, interval=.05, ai=None):
    """Recoverable engine on `root`. With restore, rebuild state from the journal
    exactly as Runner.recover_state does, before LiveSafety starts."""
    root = Path(root)
    settings = settings_for(root)
    settings = replace(settings, paper_entry_policy="recoverable",
                       alerts=replace(settings.alerts, require_remote=True))
    if ai is not None:
        # AI_REQUIRED with a fake provider transport (no network, fake key).
        from app.config.settings import AIConfig
        settings = replace(settings, ai=AIConfig(enabled=True, required=True, provider="anthropic",
                                                 anthropic_api_key="test-only", timeout_seconds=1.0))
    engine, _, journal = make_engine(root, settings=settings, ai_transport=ai)
    engine.alerts.notifiers = [FileNotifier(root / "sent.txt", hang=hang)]
    candles = uptrend_candles()
    inputs = inputs_for(candles)
    runner = Runner(engine.settings)
    runner.engine, runner.risk, runner.journal = engine, engine.risk, journal
    runner.store, runner.alerts, runner.analyzer = journal.store, engine.alerts, engine.analyzer
    runner.feed = NS(state=FeedState.CONNECTED)
    now = [inputs.now + timedelta(seconds=offset_seconds)]
    mp.setattr("app.engine.runner.now_ist", lambda: now[0])
    mp.setattr("app.engine.live_safety.now_ist", lambda: now[0])
    recovered = None
    if restore:
        recovered = recover(settings, journal.store)
        if recovered.recovery_error:
            raise RuntimeError(recovered.recovery_error)
        if recovered.day_state is not None:
            runner.risk.state = recovered.day_state
        if recovered.alert_state is not None:
            runner.alerts.state = recovered.alert_state
        if recovered.open_position is not None:
            engine.restore_position(recovered.open_position)
    close = candles[-1].close
    minute = [Candle(UNDERLYING, inputs.now - timedelta(minutes=i), 1, close, close + 1, close - 1, close, 0,
                     closed=True) for i in range(6, 0, -1)]
    runner.state.seed_candles(minute, [])
    runner.state.on_tick(Tick(engine.settings.instruments.underlying_key, now[0], close))
    safety = LiveSafety(runner, interval=interval)
    return NS(runner=runner, safety=safety, inputs=inputs, now=now, recovered=recovered, root=root)


def main(root, point):
    mp = pytest.MonkeyPatch()
    env = build(root, 1, mp, hang=point == "mid_send")
    runner, safety = env.runner, env.safety
    t0 = time.monotonic()
    while safety.status()["monitoring"] != "FLAT" and time.monotonic() - t0 < 5:
        time.sleep(.01)
    die = lambda: os._exit(9)                                     # noqa: E731
    alerts, journal = runner.alerts, runner.journal

    if point == "after_intent":
        original = alerts.send_entry
        def send_entry(*a, **k):
            result = original(*a, **k)
            if result[0]:
                die()
            return result
        alerts.send_entry = send_entry
    elif point == "before_open_write":
        journal.target.write_paper_trade = lambda position: die()
    elif point == "between_state_and_row":
        store = journal.target.store
        original_append = store.append_one
        def append_one(name, row):
            if name == "paper_trades.csv":
                die()
            return original_append(name, row)
        store.append_one = append_one
    elif point == "after_commit_before_release":
        original_release = alerts.release_entry
        def release_entry(when=None):
            journal.wait_resolved(journal.last_seq(), 5)        # committed, notice still HELD
            die()
        alerts.release_entry = release_entry
    result = runner.engine.run_cycle(env.inputs)
    print("DECISION", result.decision, "OPEN" if runner.engine.position else "FLAT", flush=True)
    if point == "mid_send":
        deadline = time.monotonic() + 10
        records = runner.settings.storage.data_path() / "alert_outbox"
        import json
        while time.monotonic() < deadline:
            # Kill DURING the SMTP send: since 24 Oct the claim (SENDING) precedes a
            # durable pre-send stamp, written just before SMTP is invoked.
            from app.alerts.outbox import _read          # retries the Windows replace lock
            docs = [_read(p) for p in records.glob("*.json")]
            if any(d.get("state") == "SENDING" and "smtp_started_at" in d for d in docs):
                die()
            time.sleep(.02)
    if point == "after_report":
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not sent_subjects(root):
            time.sleep(.02)
        print("NOTIFIED", flush=True)
        time.sleep(3600)                                          # parent kills us (TerminateProcess)
    die()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
