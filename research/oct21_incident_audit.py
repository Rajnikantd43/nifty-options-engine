"""Read-only incident inventory and preservation hashes; never scores forecasts."""
import csv
import hashlib
import json
from pathlib import Path
import re
from datetime import datetime, timedelta
from collections import Counter
import statistics

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data/research/oct21_incident_remediation"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def capture(label):
    prior = json.loads((ROOT / "data/research/postmarket_audit_2026-10-21/protected-hashes-post-20261021T1735.json").read_text())
    paths = {Path(p) for p in prior["files"] if Path(p).is_file()}
    paths.update(p for p in (ROOT / "data/2026-10-21").rglob("*") if p.is_file())
    manifest = json.loads((ROOT / "data/research/vx1_forward/manifest.json").read_text())
    paths.update(ROOT / p for p in manifest["body"]["dependencies"])
    # Protect all existing tick evidence too; not loaded as strategy outcomes.
    paths.update(p for p in Path("C:/NiftyData/ticks/2026-10-21").glob("*.jsonl"))
    hashes = {str(p): digest(p) for p in sorted(paths)}
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / f"protected-{label}.json"
    target.write_text(json.dumps({"files": hashes}, indent=1))
    result = {"files": len(hashes), "manifest_matches": all(
        digest(ROOT / p) == h for p, h in manifest["body"]["dependencies"].items())}
    if label != "before":
        before = json.loads((OUT / "protected-before.json").read_text())["files"]
        result["changed"] = [p for p, h in before.items() if hashes.get(p) != h]
    print(json.dumps(result))


def incidents():
    result = []
    for p in sorted((ROOT / "logs").glob("stall-20261021-*.log")):
        text = p.read_text()
        first = text.splitlines()[0]
        m = re.search(r"silent for (\d+)s at (\S+)", first)
        if not m:
            continue
        duration, at = int(m[1]), datetime.fromisoformat(m[2])
        result.append({"file": str(p), "detected_at": at.isoformat(),
                       "silence_at_detection_seconds": duration,
                       "approx_last_idle": (at - timedelta(seconds=duration)).isoformat(),
                       "main_stack": text[text.rfind("Thread 0x"):].splitlines()})
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "incidents.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


def metrics():
    day = ROOT / "data/2026-10-21"
    def rows(name):
        with (day / name).open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    minute = rows("candles_1m.csv")
    start = datetime.fromisoformat("2026-10-21T09:15:00+05:30")
    expected = {start + timedelta(minutes=i) for i in range(375)}
    present = {datetime.fromisoformat(r["timestamp"]) for r in minute}
    ticks = []
    with Path("C:/NiftyData/ticks/2026-10-21/NSE_FO_48704.jsonl").open() as f:
        all_ticks = [json.loads(line) for line in f if line.strip()]
    for row in all_ticks:
        received = datetime.fromisoformat(row["recv"])
        if start <= received < start + timedelta(minutes=375):
            ticks.append((received, row))
    gaps = [(a[0].isoformat(), (b[0] - a[0]).total_seconds()) for a, b in zip(ticks, ticks[1:])]
    lag = sorted(t.timestamp() - float(row["ltt"]) / 1000 for t, row in ticks)
    logs = [line for line in (ROOT / "logs/app.log").read_text(encoding="utf-8").splitlines()
            if line.startswith("2026-10-21")]
    selected = [line for line in logs if "Paper position opened:" in line]
    feed_patterns = {"ping_timeout": "ping/pong timed out", "silent_abort": "while connected; aborting",
                     "host_aborted": "Market feed socket error: ConnectionAbortedError",
                     "connection_lost": "Connection to remote host was lost", "protocol": "Market feed socket error: WebSocketProtocolException",
                     "decode": "Feed frame could not be decoded"}
    state = rows("paper_trades.csv")
    last = {r["position_id"]: r for r in state}
    result = {"minute_rows": len(minute), "missing_regular_minutes": [v.isoformat() for v in sorted(expected - present)],
              "tick_rows": len(all_ticks), "session_ticks": len(ticks),
              "receive_gaps_gt30": [g for g in gaps if g[1] > 30],
              "lag_seconds": {"median": statistics.median(lag), "p99": lag[int(.99 * (len(lag) - 1))], "max": max(lag)},
              "feed_log_counts": {name: sum(pattern in line for line in logs) for name, pattern in feed_patterns.items()},
              "position_creation_log": selected,
              "first_risk_observation": rows("position_updates.csv")[0],
              "position_final_states": [{k: r[k] for k in ("position_id", "opened_at", "closed_at", "status", "exit_reason")} for r in last.values()]}
    incidents_data = json.loads((OUT / "incidents.json").read_text())
    for incident in incidents_data:
        detected = datetime.fromisoformat(incident["detected_at"])
        before = [(t, r) for t, r in ticks if t <= detected]
        latest = before[-1] if before else None
        incident["latest_futures_at_detection"] = ({"received_at": latest[0].isoformat(),
            "receive_age_seconds": (detected - latest[0]).total_seconds(), "price": latest[1]["ltp"],
            "exchange_age_seconds": detected.timestamp() - latest[1]["ltt"] / 1000} if latest else None)
        incident["nearby_feed_logs"] = [line for line in logs if "nifty.feed" in line and
            abs((datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=start.tzinfo) - detected).total_seconds()) <= 90]
    result["incident_context"] = incidents_data
    (OUT / "independent-metrics.json").write_text(json.dumps(result, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != "incident_context"}, indent=2))


if __name__ == "__main__":
    import sys
    if sys.argv[1] == "incidents":
        incidents()
    elif sys.argv[1] == "metrics":
        metrics()
    else:
        capture(sys.argv[1])
