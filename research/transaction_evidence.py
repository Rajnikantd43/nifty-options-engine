"""Entry/exit transaction evidence for the recoverable paper policy (synthetic, read-only).

Runs one paper entry and one stop exit on temporary fixtures with a fake SMTP
that takes 4.5 s (the measured real latency), and records, with monotonic
timestamps: each position transition's durable commit, each notice's release
and delivery, and what the engine reported. Also records one stalled-commit
entry. No network, no live data.

    python -m research.transaction_evidence <out.json>
"""
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from app.alerts.base import DeliveryResult
from app.market_data.models import Tick
from tests.hardkill_child import build

T0 = time.monotonic()


def stamp():
    return round(time.monotonic() - T0, 3)


def run(stall_commit):
    trace = []
    root = Path(tempfile.mkdtemp())
    mp = pytest.MonkeyPatch()
    env = build(root, 1, mp)
    runner, journal = env.runner, env.runner.journal
    notifier = runner.alerts.notifiers[0]
    gate = threading.Event()
    if not stall_commit:
        gate.set()

    def send(subject, body):
        trace.append({"t": stamp(), "event": "SMTP_START", "subject": subject[:60]})
        time.sleep(4.5)
        trace.append({"t": stamp(), "event": "DELIVERED", "subject": subject[:60]})
        return DeliveryResult("email", True, 1)
    notifier.send = send
    original = journal.target.write_paper_trade

    def write(position):
        gate.wait(30)
        ok = original(position)
        trace.append({"t": stamp(), "event": "DURABLE", "position": position.position_id,
                      "status": "OPEN" if position.is_open else "CLOSED", "ok": ok})
        return ok
    journal.target.write_paper_trade = write
    try:
        deadline = time.monotonic() + 5
        while env.safety.status()["monitoring"] != "FLAT" and time.monotonic() < deadline:
            time.sleep(.01)
        trace.append({"t": stamp(), "event": "CYCLE_START"})
        result = runner.engine.run_cycle(env.inputs)
        trace.append({"t": stamp(), "event": "ENGINE_REPORTED", "decision": str(result.decision),
                      "alert_sent": result.alert_sent, "notes": [n for n in result.notes if "COMMIT" in n]})
        if stall_commit:
            time.sleep(1)
            trace.append({"t": stamp(), "event": "RELEASE_WRITE_STALL"})
            gate.set()
        position = runner.engine.position
        time.sleep(6)
        runner.state.on_tick(Tick(runner.settings.instruments.underlying_key, env.now[0], position.plan.stop - 10))
        runner.state.on_tick(Tick(position.contract.instrument_key, env.now[0], 1, bid_price=1))
        trace.append({"t": stamp(), "event": "STOP_BREACH_QUOTED"})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and sum(e["event"] == "DELIVERED" for e in trace) < 2:
            time.sleep(.05)
        outbox = runner.settings.storage.data_path() / "alert_outbox"
        records = [json.loads(p.read_text()) for p in outbox.glob("*.json")]
        return {"stalled_commit": stall_commit, "trace": sorted(trace, key=lambda e: e["t"]),
                "outbox": [{k: r.get(k) for k in ("kind", "state", "commit", "created_at", "released_at")}
                           for r in records],
                "transitions": list(journal.transitions.values()),
                "events": [e for e in runner.journal.target.store.read("system_events.csv")
                           if e.get("component") == "entry_txn"]}
    finally:
        gate.set()
        env.safety.close()
        mp.undo()


def main(out):
    result = {"scope": "synthetic fixtures; recoverable policy; fake SMTP 4.5 s; no network",
              "normal": run(False), "stalled_commit": run(True)}
    for case in ("normal", "stalled_commit"):
        trace = result[case]["trace"]
        # Every notice's SMTP send starts after the durable commit it describes.
        result[case]["ordering_ok"] = all(
            any(d["event"] == "DURABLE" and d["status"] == status and d["t"] <= s["t"] for d in trace)
            for s, status in [(e, "OPEN" if "SETUP" in e["subject"].upper() else "CLOSED")
                              for e in trace if e["event"] == "SMTP_START"])
    Path(out).write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    print(json.dumps({c: {"ordering_ok": result[c]["ordering_ok"],
                          "trace": [(e["t"], e["event"], e.get("status") or e.get("subject") or e.get("decision"))
                                    for e in result[c]["trace"]]} for c in ("normal", "stalled_commit")}, indent=1))


if __name__ == "__main__":
    main(sys.argv[1])
