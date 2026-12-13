"""Score immutable local shadow forecasts; no exchange verification or tuning."""
import csv
import hashlib
import json
import math
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path


def score(document, bars, as_of):
    issued = datetime.fromisoformat(document["issued_at"])
    recorded = datetime.fromisoformat(document["recorded_at"])
    if any(t.tzinfo is None for t in (issued, recorded, as_of)):
        raise ValueError("Timezone-aware times required")
    outcomes = []
    for forecast in document["prediction"].get("forecasts", []):
        target = datetime.fromisoformat(forecast["target_time"])
        result = {"target_time": target.isoformat(), "horizon_minutes": forecast["horizon_minutes"]}
        if target.tzinfo is None or not issued <= recorded < target or document.get('instrument_key', 'NSE_INDEX|Nifty 50') != 'NSE_INDEX|Nifty 50':
            result["status"] = "INVALID_RECEIPT"
        elif target > as_of:
            result["status"] = "PENDING"
        elif target not in bars or len(bars[target]) != 1:
            result["status"] = "MISSING_OR_DUPLICATE_OUTCOME"
        else:
            actual = bars[target][0]
            values = [actual, forecast["lower"], forecast["upper"], forecast["point_forecast"]]
            if not all(math.isfinite(v) and v > 0 for v in values) or not forecast["lower"] <= forecast["upper"]:
                result["status"] = "INVALID_PRICE"
            else:
                result.update(status="SCORED", actual_close=actual,
                              inside_range=forecast["lower"] <= actual <= forecast["upper"],
                              absolute_error=abs(actual-forecast["point_forecast"]))
        outcomes.append(result)
    return outcomes


def build(data, day, as_of):
    root = Path(data)
    path = root / str(day) / "candles_5m.csv"
    hashes, bars = {}, {}
    if path.exists():
        raw = path.read_bytes()
        hashes[str(path.name)] = hashlib.sha256(raw).hexdigest()
        for row in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            if row.get("closed") != "true" or row.get("instrument_key") != "NSE_INDEX|Nifty 50" or row.get("interval_minutes") != "5": continue
            start = datetime.fromisoformat(row["timestamp"])
            if start.date() != day: continue
            bars.setdefault(start+timedelta(minutes=5), []).append(float(row["close"]))
    results, abstentions = [], 0
    for path in sorted((root / "shadow_agents" / str(day) / "forecasts").glob("*.json")):
        raw = path.read_bytes()
        hashes[path.name] = hashlib.sha256(raw).hexdigest()
        document = json.loads(raw)
        abstentions += document["prediction"].get("status") == "ABSTAIN"
        results.append({"forecast_file": path.name, "outcomes": score(document, bars, as_of)})
    outcomes = [o for r in results for o in r["outcomes"]]
    scored = [o for o in outcomes if o["status"] == "SCORED"]
    return {"evidence": "LOCAL_RECEIPT_RECORDED_NOT_INDEPENDENT_EXCHANGE_VERIFICATION",
            "source_hashes": hashes, "records": results, "abstentions": abstentions,
            "counts": dict(Counter(o["status"] for o in outcomes)),
            "mean_absolute_error": sum(o["absolute_error"] for o in scored)/len(scored) if scored else None,
            "range_coverage": sum(o["inside_range"] for o in scored)/len(scored) if scored else None,
            "limitation": "Overlapping forecasts; no profitability or causal agent contribution inference"}
