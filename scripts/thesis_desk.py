"""Thesis desk service (shadow only, 30 Oct 2026): the unified decision record.

Each engine cycle (a new row in data/<day>/market_snapshots.csv) it builds the
evidence packet, asks the AI for a decision record and lets code check triggers,
invalidations and limits. Two arms run on the same cycle: FULL (all layers) and
PRICE_ONLY (no global/economics, order flow or news), so the nightly scorer can
tell whether those inputs helped. Paper records only: no engine, risk engine,
notifier or broker is touched, and the engine's AI budget is not used.

    pythonw scripts/thesis_desk.py                    # service (started by start_background.ps1)
    python scripts/thesis_desk.py --replay 2026-10-30 [--fake] [--out DIR]

Stop on purpose: create data/THESIS_DESK_STOP. Budget: THESIS_MAX_CALLS_PER_DAY per arm (80).
"""

import argparse
import json
import sys
import time
import traceback
from datetime import datetime, time as dtime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config.settings import load_settings  # noqa: E402
from app.utils.durable_artifacts import atomic_json  # noqa: E402
from app.utils.session_lock import SessionLock  # noqa: E402
from app.utils.time_utils import now_ist  # noqa: E402
from research.thesis_desk import ai as desk_ai, evidence  # noqa: E402
from research.thesis_desk.desk import DEFAULT_MAX_CALLS, Desk  # noqa: E402

ARMS = (("full", False), ("price_only", True))
ACTIVE = (dtime(9, 15), dtime(15, 35))
POLL_SECONDS = 15
REPLAY_OUT = Path("C:/NiftyData/research_work/thesis_replay")


def max_calls():
    import os
    try:
        return max(0, int(os.environ.get("THESIS_MAX_CALLS_PER_DAY", DEFAULT_MAX_CALLS)))
    except ValueError:
        return DEFAULT_MAX_CALLS


def fake_author(transport, config, payload):
    """Deterministic stand-in for --fake replays: always WAIT. Tests the pipeline, not the AI."""
    return ({"thesis": "fake replay", "market_state": "UNCLEAR", "bias": "NEUTRAL", "playbook": "NONE",
             "supporting": [], "conflicting": [], "missing_or_stale": [], "alternative": "",
             "call_case": "", "put_case": "", "wait_case": "fake", "relation_to_active": "NONE",
             "action": "WAIT", "direction": "NONE",
             "trigger": {"bar": "CLOSE", "op": "ABOVE", "level": "NONE"},
             "invalidation": {"bar": "CLOSE", "op": "BELOW", "level": "NONE"},
             "stop_level": "NONE", "target_level": "NONE", "expiry_minutes": 30},
            {"latency_seconds": 0.0, "error": None})


class Service:
    def __init__(self, settings, day, out_root, transport, base_rates, author=desk_ai.author, clock=None,
                 replay=False):
        self.settings, self.day = settings, day
        self.sources = evidence.Sources(settings.storage.data_path() / day.isoformat(), replay=replay)
        self.base_rates = base_rates
        self.desks = [(Desk(arm, out_root / arm, transport, settings.ai, max_calls(), author, clock), price_only)
                      for arm, price_only in ARMS]

    def cycle(self, as_of):
        """Run every arm on the newest cycle at or before as_of. Returns {arm: outcome}."""
        results = {}
        for desk, price_only in self.desks:
            packet = evidence.build(self.sources, self.day, as_of, self.base_rates, price_only=price_only)
            if packet is None:
                results[desk.arm] = "NO_CYCLE"
                continue
            bars = evidence.closed_bars(self.sources, self.day, datetime.fromisoformat(packet["as_of"]))
            results[desk.arm] = desk.step(packet, bars)
        return results


def replay(day, fake, out, env_file=None):
    settings = load_settings(env_file)
    transport = (lambda config, payload: "") if fake else desk_ai.transport_for(settings.ai)
    if not fake and transport is None:
        print("AI is not configured; use --fake for a pipeline-only replay")
        return 2
    out_root = (out or REPLAY_OUT) / day.isoformat()
    if any((out_root / arm / "state.json").exists() for arm, _ in ARMS):
        print(f"{out_root} already has a replay; choose another --out")
        return 2
    # Base rates stop before the replayed day as well as at the fixed cutoff (no look-ahead).
    base_rates = evidence.BaseRates(end=min(evidence.BASE_RATE_END, day.isoformat()))
    service = Service(settings, day, out_root, transport, base_rates,
                      author=fake_author if fake else desk_ai.author, replay=True)
    stamps = [at for at, _ in evidence.snapshots(service.sources) if at.date() == day]
    for at in stamps:
        results = service.cycle(at)
        print(at.strftime("%H:%M"), results, flush=True)
    print("replay written to", out_root)
    return 0


STOPPED = object()


def retrying(action, data, sleep=None):
    """Run action, retrying every minute on OSError (a transient Windows lock); STOPPED on a STOP file."""
    while True:
        try:
            return action()
        except OSError:
            if (data / "THESIS_DESK_STOP").exists():
                return STOPPED
            (sleep or time.sleep)(60)


def run_service():
    settings = load_settings()
    data = settings.storage.data_path()
    lock = SessionLock(data / "thesis_desk.lock")
    acquired = retrying(lock.acquire, data)
    if acquired is STOPPED:
        return 0
    if not acquired:
        print("thesis desk already running")
        return 0
    try:
        # Initialisation retries on its own, with the lock held: a retry must not mistake our own
        # lock for another desk.
        ready = retrying(lambda: (desk_ai.transport_for(settings.ai), evidence.BaseRates()), data)
        if ready is STOPPED:
            return 0
        transport, base_rates = ready
        return serve(settings, data, transport, base_rates)
    finally:
        lock.release()


def serve(settings, data, transport, base_rates):
    service, errors = None, 0
    while not (data / "THESIS_DESK_STOP").exists():
        now = now_ist()
        if now.weekday() >= 5 or not ACTIVE[0] <= now.time() <= ACTIVE[1]:
            time.sleep(60)
            continue
        status = {"at": now.isoformat(), "mode": "SHADOW_ONLY", "errors": errors,
                  "ai_configured": transport is not None}
        try:
            if service is None or service.day != now.date():
                service = Service(settings, now.date(), data / now.date().isoformat() / "thesis_desk",
                                  transport, base_rates, clock=now_ist)
            status["results"] = service.cycle(now)
        except Exception as error:                # a research desk must never crash the session
            errors += 1
            status["last_error"] = type(error).__name__
            # Frames only, no exception message: nothing a provider returned can reach the log.
            try:                                  # best effort: a full or locked disk must not end the loop
                folder = data / now.date().isoformat() / "thesis_desk"
                folder.mkdir(parents=True, exist_ok=True)
                with (folder / "errors.log").open("a", encoding="utf-8") as log:
                    log.write(f"{now.isoformat()} {type(error).__name__}\n"
                              + "".join(traceback.format_tb(error.__traceback__, limit=6)) + "\n")
            except OSError:
                pass
        try:
            atomic_json(data / now.date().isoformat() / "thesis_desk" / "status.json", status)
        except OSError:
            pass
        time.sleep(POLL_SECONDS)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", type=lambda s: datetime.strptime(s, "%Y-%m-%d").date())
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--env-file", type=Path, help="replay only: settings file (e.g. the live .env)")
    args = parser.parse_args(argv)
    if args.replay:
        return replay(args.replay, args.fake, args.out, args.env_file)
    return run_service()


if __name__ == "__main__":
    sys.exit(main())
