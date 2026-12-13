"""Read-only session evidence aggregation; no training, tuning or promotion."""
import argparse
import csv
import hashlib
import json
import io
import os
import tempfile
import math
from time import sleep
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.utils.time_utils import regular_session_interval, require_aware

ROOT = Path(__file__).resolve().parents[1]
VERSION = 2


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt, delay in enumerate((0.05, 0.1, 0.2, 0.4, 0.8, 0)):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                sleep(delay)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def rows(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def build(data, day):
    from app.utils.session_lock import SessionLock
    lock = SessionLock(Path(data) / "RUNNING.lock")
    if not lock.acquire():
        raise ValueError("Trading writer is active; evidence deferred")
    try:
        return _build(data, day)
    finally:
        lock.release()


def _build(data, day):
    folder = Path(data) / day.isoformat()
    manifests = []
    for path in (Path(data) / 'runs').glob('*.json'):
        record = json.loads(path.read_text(encoding='utf-8'))
        if record.get('day') == str(day): manifests.append(record)
    if manifests:
        latest_run = max(manifests, key=lambda r: r['started_at'])
        if latest_run.get('state') != 'CLOSED' or latest_run.get('shadow_state') != 'DRAINED':
            raise ValueError('Latest run has incomplete producers')
        if latest_run.get('orderflow_state', 'DRAINED') != 'DRAINED' or any(v != 'DRAINED' for v in latest_run.get('cleanup', {}).values()):
            raise ValueError('Latest run has incomplete producers')
    inputs = [folder / name for name in ("system_events.csv", "paper_trades.csv", "market_snapshots.csv", "candles_1m.csv", "claude_predictions.csv", "ai_decisions.csv")]
    captured = {p.name: p.read_bytes() if p.exists() else None for p in inputs}
    hashes = {name: hashlib.sha256(blob).hexdigest() if blob is not None else None for name, blob in captured.items()}
    def snapshot(name):
        blob = captured[name]
        return list(csv.DictReader(io.StringIO(blob.decode("utf-8-sig")))) if blob else []
    for p in inputs:
        if (p.read_bytes() if p.exists() else None) != captured[p.name]:
            raise ValueError("Evidence changed during capture")
    events = snapshot("system_events.csv")
    if not events or events[-1].get("event") != "session ended" or not events[-1].get("timestamp", "").startswith(day.isoformat()):
        raise ValueError("Latest session event must confirm shutdown")
    end = datetime.fromisoformat(events[-1]["timestamp"])
    if end.tzinfo is None:
        raise ValueError('Shutdown time must be timezone-aware')
    if manifests and end < datetime.fromisoformat(latest_run['started_at']):
        raise ValueError('Shutdown belongs to an earlier run')
    for name in ("market_snapshots.csv", "ai_decisions.csv", "candles_1m.csv"):
        if any(datetime.fromisoformat(r["timestamp"]) > end for r in snapshot(name) if r.get("timestamp")):
            raise ValueError("Evidence is newer than shutdown")
    latest = {r["position_id"]: r for r in snapshot("paper_trades.csv")}
    closed = [r for r in latest.values() if r.get("status") == "CLOSED"]
    priced = [r for r in closed if r.get("total_pnl") not in (None, "") and r.get("exit_premium") not in (None, "")]
    snaps = snapshot("market_snapshots.csv")
    bars = {}
    invalid_bars = 0
    duplicates = 0
    for r in snapshot("candles_1m.csv"):
        t = datetime.fromisoformat(r["timestamp"])
        if t.tzinfo is None:
            invalid_bars += 1
            continue
        t = require_aware(t)
        if t.date() == day and regular_session_interval(t, 1) and r.get("closed") == "true" and r.get("instrument_key") == "NSE_INDEX|Nifty 50":
            prices = [float(r[k]) for k in ('open', 'high', 'low', 'close')]
            o, h, low, c = prices
            if not all(math.isfinite(v) and v > 0 for v in prices) or not low <= min(o,c) <= max(o,c) <= h:
                invalid_bars += 1
                continue
            duplicates += t in bars
            bars[t] = r
    expected = { (datetime.combine(day, time(9,15)) + timedelta(minutes=i)).strftime("%H:%M") for i in range(375) }
    observed = {t.strftime("%H:%M") for t in bars}
    ordered = [bars[t] for t in sorted(bars)]
    ohlc = None if not ordered else dict(open=float(ordered[0]["open"]), high=max(float(r["high"]) for r in ordered), low=min(float(r["low"]) for r in ordered), close=float(ordered[-1]["close"]))
    predictions = snapshot("claude_predictions.csv")
    from research.forecast_scorecard import build as score_forecasts
    scorecard = score_forecasts(data, day, end)
    # Existing journal has no independently verifiable creation receipt. Never
    # turn self-reported labels into independently scored prediction accuracy.
    journal_labels = Counter((r.get("direction_result") or "UNRESOLVED").split(" ")[0] for r in predictions)
    risks = []
    if invalid_bars: risks.append(f"Invalid minute bars excluded: {invalid_bars}")
    if expected-observed: risks.append("Incomplete regular-session minute coverage")
    if duplicates: risks.append("Duplicate minute timestamps; last row used for descriptive OHLC")
    if len(priced) != len(closed): risks.append("Unpriced closed positions excluded from net P&L")
    if any(r.get("status") == "OPEN" for r in latest.values()): risks.append("Open paper positions remain")
    if any(value is None for value in hashes.values()): risks.append("Some evidence inputs are missing")
    return dict(schema_version=VERSION, day=day.isoformat(), mode="REPORT_ONLY", source_hashes=hashes,
                code_hash=hashlib.sha256(Path(__file__).read_bytes() + (Path(__file__).parent/'forecast_scorecard.py').read_bytes()).hexdigest(), final_event=events[-1],
                shadow_forecasts=scorecard,
                run_manifests=manifests, finality_basis='RUN_MANIFEST' if manifests else 'LEGACY_EVENT_ONLY',
                quality=dict(flags=risks, missing_minutes=sorted(expected-observed), duplicate_minutes=duplicates, ohlc=ohlc, ohlc_status="LOCAL_OBSERVATIONS_NOT_INDEPENDENTLY_VERIFIED"),
                engine=dict(closed=len(closed), priced=len(priced), net=sum(float(r["total_pnl"]) for r in priced), exit_reasons=dict(Counter(r["exit_reason"] for r in closed))),
                regimes=dict(Counter(r.get("regime", "UNKNOWN") for r in snaps)),
                health=dict(Counter(r.get("system_health", "UNKNOWN") for r in snaps)),
                predictions=dict(rows=len(predictions), recorded_labels=dict(journal_labels), accuracy_status="UNVERIFIED_RECEIPT_AND_OUTCOME_ALIGNMENT", independently_scored=0),
                next_review=["Resolve data-quality flags before performance interpretation", "Score timestamp-auditable predictions on their original horizons", "Evaluate pullback confirmation against unchanged baseline; do not promote from recent sessions"],
                limitations=["No causal attribution, model training, strategy tuning or promotion", "No options execution replay or independent source verification", "Normal 09:15–15:30 session only; special sessions need calendar support", "Regime counts describe observations, not regime profitability"])


def write(data, day, output):
    report = build(data, day)
    payload = json.dumps(report, indent=2, sort_keys=True)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()[:16]
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{day}-{fingerprint}.json"
    if not path.exists() or path.read_text(encoding="utf-8") != payload:
        atomic_text(path, payload)
    md = path.with_suffix(".md")
    if True:  # Re-render deterministically so partial/corrupt Markdown is repaired too.
        text = f"# Daily evidence — {day}\n\nREPORT_ONLY; no automatic strategy changes.\n\n"
        text += f"Paper positions: {report['engine']['closed']} closed; {report['engine']['priced']} priced. Net: Rs {report['engine']['net']:.2f}.\n\n"
        text += "## Data quality\n\n" + "\n".join("- " + s for s in (report['quality']['flags'] or ["No checks flagged; this is not independent source verification"]))
        text += "\n\nPrediction accuracy is unverified: existing labels lack independently verified receipt/outcome alignment.\n\n## Next review\n\n" + "\n".join("- " + s for s in report['next_review'])
        text += "\n\n## Limits\n\n" + "\n".join("- " + s for s in report['limitations']) + "\n"
        text += "\n## Immutable shadow forecast scorecard\n\n"
        text += f"Outcome counts: {report['shadow_forecasts']['counts']}; abstentions: {report['shadow_forecasts']['abstentions']}.\n"
        text += f"Range coverage: {report['shadow_forecasts']['range_coverage']}; mean absolute error: {report['shadow_forecasts']['mean_absolute_error']}.\n"
        text += "Local recorded observations only; legacy journals are not retroactively certified.\n"
        atomic_text(md, text)
    atomic_text(path.with_suffix(".complete.json"), json.dumps({"json_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "markdown_sha256": hashlib.sha256(md.read_bytes()).hexdigest()}))
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    print(write(args.data, args.day, ROOT / "research" / "reports" / "daily"))


if __name__ == "__main__":
    main()
