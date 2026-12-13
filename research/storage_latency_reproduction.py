"""Reproduce the 23 Oct storage entry blocks on synthetic fixtures (24 Oct 2026).

Runs the real engine, LiveSafety, ordered journal and outbox of whichever source
tree is first on sys.path (the deployed c992cec tree, or the candidate), with the
same seeded storage latency injected into every journal append and every outbox
sweep. Time is compressed 50x: a cycle every 6 s, the 60 s recovery window
scaled to 1.2 s, the 300 s gap hold to 6 s. Each cycle runs the real
`run_cycle`; the entry guard records the safety blocks and then refuses, so no
position opens during the flat phase. A 60 s open-position phase follows, with
5 Hz price updates through `monitor_price` (the 23 Oct 11:15-11:18 pattern).

Latency model (per write): 97% 1-20 ms, 2% 120-450 ms, 1% 0.5-1.5 s; the tail
is from the 23 Oct after-hours probe (OneDrive p99 300 ms, max 580 ms) widened
for in-session sync of growing files. It is a model, not a measurement of
the session itself. Synthetic data only; no network, email or broker.

    python research/storage_latency_reproduction.py --tree <source tree> --out <json>
"""
import argparse
import json
import random
import sys
import tempfile
import time
from pathlib import Path


def latency(rng):
    roll = rng.random()
    if roll < .01:
        return rng.uniform(.5, 1.5)
    if roll < .03:
        return rng.uniform(.12, .45)
    return rng.uniform(.001, .02)


def run(tree, cycles, seed):
    sys.path.insert(0, str(tree))
    from _pytest.monkeypatch import MonkeyPatch
    import app.engine.live_safety as safety_module
    from tests.hardkill_child import build
    from tests.test_oct21_incident_safety import eventually
    mp = MonkeyPatch()
    mp.setattr(safety_module, "RECOVERY_SECONDS", 1.2)
    mp.setattr(safety_module, "GAP_HOLD_SECONDS", 6.0)
    root = Path(tempfile.mkdtemp(prefix="latency-repro-"))
    env = build(root, 1, mp)
    rng_write, rng_scan = random.Random(seed), random.Random(seed + 1)
    result = {"tree": str(tree), "cycles": cycles, "seed": seed, "flat": [], "position": {}}
    try:
        eventually(lambda: env.safety.status()["monitoring"] in ("FLAT", "VERIFIED"), timeout=5)
        store = env.runner.journal.target.store
        append = store.append
        mp.setattr(store, "append", lambda name, rows: (time.sleep(latency(rng_write)), append(name, rows))[1])
        alerts = env.runner.alerts
        scan = alerts._scan
        alerts._scan = lambda: (time.sleep(latency(rng_scan)), scan())[1]
        engine = env.runner.engine
        guard = engine.entry_guard
        seen = {}

        def recording_guard(snapshot, *args, **kwargs):
            seen["blocks"] = list(guard(snapshot, *args, **kwargs))
            return seen["blocks"] + ["SIMULATION_NO_ENTRY"]
        engine.entry_guard = recording_guard
        for index in range(cycles):
            seen.clear()
            engine.run_cycle(env.inputs)
            blocks = seen.get("blocks", ["GUARD_NOT_REACHED"])
            result["flat"].append({"cycle": index, "io_block": "CRITICAL_IO_UNHEALTHY" in blocks,
                                   "blocks": blocks})
            time.sleep(6.0)
        # Open-position phase: one real entry, then 5 Hz price updates for 60 s.
        engine.entry_guard = guard
        before = env.runner.journal.lane.faults
        opened = engine.run_cycle(env.inputs)
        position = engine.position
        updates = 0
        if position is not None and position.is_open:
            end = time.monotonic() + 60
            while time.monotonic() < end:
                engine.monitor_price(env.now[0], env.inputs.spot, position.entry_premium)
                updates += 1
                time.sleep(.2)
        result["position"] = {"opened": bool(position is not None and position.is_open),
                              "alert_sent": bool(opened.alert_sent), "price_updates": updates,
                              "journal_fault_events": env.runner.journal.lane.faults - before,
                              "journal_healthy_after": bool(env.runner.journal.healthy)}
        eventually(env.runner.journal.lane.idle, timeout=60)
        result["rows_written"] = {name: store.row_count(name)
                                  for name in ("decision_inputs.csv", "position_updates.csv")}
        result["lanes"] = {"journal": env.runner.journal.lane.status(), "outbox": alerts.io.status()}
    finally:
        env.safety.close()
        mp.undo()
    flat = result["flat"]
    result["summary"] = {"flat_cycles": len(flat), "io_blocked_cycles": sum(c["io_block"] for c in flat),
                         **result["position"]}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tree", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--cycles", type=int, default=75)
    parser.add_argument("--seed", type=int, default=20261023)
    args = parser.parse_args()
    result = run(args.tree.resolve(), args.cycles, args.seed)
    args.out.write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    print(json.dumps(result["summary"], indent=1))


if __name__ == "__main__":
    main()
