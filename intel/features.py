"""Deterministic pre-open feature snapshots built from stored observations.

This is a TRANSFORMATION layer, stored apart from observations
(`<data_dir>/features/pre_open/`). It makes no prediction, produces no single
score and is not read by S3, the engine or any LLM prompt.

Strict point-in-time rule: an observation is used only if it is
`pit_eligible`, has status OK and `available_at <= decision_time - margin`.
Backfilled data is never eligible, so a feature that needs it reports itself
missing instead. The calendar is a MANUAL schedule; an event is used only if the
revision was observed at or before the decision time, and that basis is stated.

Every feature carries the exact inputs (source, record_id, revision) it used,
and every missing feature carries a reason. Missing values are null, never 0.
"""

from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

from app.utils.time_utils import IST
from intel.store import IntelStore, checksum, make_record

FEATURE_SOURCE = "pre_open"
FEATURE_VERSION = "pre-open-features-v1-2026-10-10"
DEFAULT_MARGIN = timedelta(seconds=60)
LOOKBACK_DAYS = 10
US_KEYS = ("GLOBAL_INDEX|^GSPC", "GLOBAL_INDEX|^DJI")
ASIA_KEYS = ("GLOBAL_INDEX|^N225", "GLOBAL_INDEX|^HSI")
GIFT_KEY = "GLOBAL_INDEX|SGX NIFTY"
GIFT_MAX_AGE = timedelta(minutes=20)
GIFT_BASE_CLOCK = dtime(15, 30)
EVENT_HORIZON_HOURS = 72
NEWS_WINDOW = timedelta(hours=24)


def _ref(record):
    return {"source": record["source"], "record_id": record["record_id"], "revision": record["revision"]}


def _missing(reason):
    return {"value": None, "missing_reason": reason, "inputs": []}


class Snapshot:
    """Read-only view of the observation store as of a decision time."""

    def __init__(self, store: IntelStore, decision_time: datetime, margin=DEFAULT_MARGIN):
        if decision_time.tzinfo is None:
            raise ValueError("decision_time must be timezone-aware")
        self.store = store
        self.decision = decision_time
        self.cutoff = decision_time - margin
        first_day = (decision_time.astimezone(IST).date() - timedelta(days=LOOKBACK_DAYS))
        self.first_day = first_day

    def _records(self, source):
        for path in self.store.files(source):
            if date.fromisoformat(path.stem) < self.first_day:
                continue
            yield from self.store.read(source, path.stem)

    def eligible(self, source):
        out = []
        for r in self._records(source):
            if (r.get("pit_eligible") and r["status"] == "OK" and r["available_at"]
                    and datetime.fromisoformat(r["available_at"]) <= self.cutoff):
                out.append(r)
        return out

    def observed(self, source):
        """For MANUAL sources: revisions observed by the cutoff (latest per record_id)."""
        latest = {}
        for r in self._records(source):
            if datetime.fromisoformat(r["observed_at"]) <= self.cutoff:
                latest[r["record_id"]] = r
        return list(latest.values())


def previous_session_change(snap: Snapshot, key: str):
    bars = {}
    for r in snap.eligible("global_indices"):
        p = r["payload"]
        if p.get("instrument_key") != key or p.get("bar") != "1D":
            continue
        if datetime.fromisoformat(p["session_close_at"]) > snap.cutoff:
            continue
        bars[p["session_date"]] = r          # later revisions replace earlier ones
    if len(bars) < 2:
        return _missing("FEWER_THAN_TWO_ELIGIBLE_COMPLETED_SESSIONS")
    (d0, r0), (d1, r1) = sorted(bars.items())[-2:]
    c0, c1 = r0["payload"]["close"], r1["payload"]["close"]
    return {"value": round((c1 - c0) / c0 * 100, 4), "unit": "percent_close_to_close",
            "session_date": d1, "prior_session_date": d0, "missing_reason": None,
            "inputs": [_ref(r0), _ref(r1)]}


def gift_overnight(snap: Snapshot):
    quotes = [r for r in snap.eligible("global_indices")
              if r["payload"].get("instrument_key") == GIFT_KEY and r["source_time"]
              and "|Q|" in r["record_id"]]
    if not quotes:
        return _missing("NO_ELIGIBLE_GIFT_QUOTE")
    current = max(quotes, key=lambda r: r["source_time"])
    traded = datetime.fromisoformat(current["source_time"])
    if snap.decision - traded > GIFT_MAX_AGE:
        return _missing("LATEST_GIFT_QUOTE_OLDER_THAN_20_MIN")
    today = snap.decision.astimezone(IST).date()
    bases = [r for r in quotes
             if datetime.fromisoformat(r["source_time"]).astimezone(IST).date() < today
             and datetime.fromisoformat(r["source_time"]).astimezone(IST).time() <= GIFT_BASE_CLOCK]
    if not bases:
        return _missing("NO_GIFT_QUOTE_AT_OR_BEFORE_15:30_ON_AN_EARLIER_DAY")
    base = max(bases, key=lambda r: r["source_time"])
    p0, p1 = base["payload"]["last_price"], current["payload"]["last_price"]
    return {"value": round((p1 - p0) / p0 * 100, 4), "unit": "percent",
            "definition": "latest GIFT quote vs last GIFT quote at/before 15:30 IST on an earlier day",
            "base_time": base["source_time"], "current_time": current["source_time"],
            "missing_reason": None, "inputs": [_ref(base), _ref(current)]}


def mcx_crude_move(snap: Snapshot):
    quotes = [r for r in snap.eligible("mcx_crude") if "|Q|" in r["record_id"] and r["source_time"]]
    if not quotes:
        return _missing("NO_ELIGIBLE_MCX_QUOTE")
    q = max(quotes, key=lambda r: r["source_time"])
    p = q["payload"]
    if p.get("net_change") is None or not p.get("last_price"):
        return _missing("PROVIDER_NET_CHANGE_MISSING")
    reference = p["last_price"] - p["net_change"]
    if reference <= 0:
        return _missing("INVALID_REFERENCE_PRICE")
    rolled = [r for r in snap.eligible("mcx_crude") if r["record_id"].startswith("rollover|")
              and snap.decision - datetime.fromisoformat(r["observed_at"]) <= timedelta(days=3)]
    return {"value": round(p["net_change"] / reference * 100, 4), "unit": "percent",
            "definition": "provider net_change of ONE contract (reference-close semantics unverified)",
            "contract": p["contract"]["instrument_key"], "contract_expiry": p["contract"]["expiry"],
            "quote_time": q["source_time"], "rolled_within_3_days": bool(rolled),
            "missing_reason": None, "inputs": [_ref(q)]}


def event_proximity(snap: Snapshot):
    events, inputs = [], []
    for r in snap.observed("calendar"):
        p = r["payload"]
        if p.get("status") == "CANCELLED":
            continue
        cert = p.get("certainty") or {"date": "UNKNOWN", "time": p.get("time_status"), "lifecycle": "UNKNOWN"}
        if r["source_time"]:
            hours = (datetime.fromisoformat(r["source_time"]) - snap.decision).total_seconds() / 3600
            if 0 <= hours <= EVENT_HORIZON_HOURS:
                events.append({"event_id": r["record_id"], "category": p["category"],
                               "hours_until": round(hours, 2), "certainty": cert})
                inputs.append(_ref(r))
        else:
            days = (date.fromisoformat(p["scheduled_date"]) - snap.decision.astimezone(IST).date()).days
            if 0 <= days <= EVENT_HORIZON_HOURS // 24:
                events.append({"event_id": r["record_id"], "category": p["category"],
                               "hours_until": None, "days_until": days, "certainty": cert})
                inputs.append(_ref(r))
    events.sort(key=lambda e: (e["hours_until"] is None, e["hours_until"] or 0, e.get("days_until", 0)))
    return {"value": events, "availability_basis": "manual calendar revision observed by cutoff",
            "missing_reason": None if inputs or snap.observed("calendar") else "NO_CALENDAR_OBSERVED",
            "inputs": inputs}


def news_counts(snap: Snapshot):
    start = snap.decision - NEWS_WINDOW
    articles = [r for r in snap.eligible("news_upstox")
                if start <= datetime.fromisoformat(r["available_at"])]
    ids = {r["record_id"] for r in articles}
    per_key = {}
    for r in snap.eligible("news_upstox_map"):
        if r["payload"]["article_id"] in ids:
            per_key[r["payload"]["instrument_key"]] = per_key.get(r["payload"]["instrument_key"], 0) + 1
    coverage = [r for r in snap.eligible("news_upstox_coverage")
                if start <= datetime.fromisoformat(r["available_at"])]
    polled = sorted({k for r in coverage for k in r["payload"]["requested_keys"]})
    universe = max((r["payload"]["universe_size"] for r in coverage), default=None)
    if not coverage:
        return _missing("NO_NEWS_POLL_IN_LAST_24H")
    # Shadow LLM labels available by the cutoff (counts only; one label per article,
    # latest model/prompt). Unlabelled articles are counted as such, never as neutral.
    labels, label_refs = {}, []
    for r in snap.eligible("news_sentiment"):
        if r["payload"]["article_id"] in ids:
            labels[r["payload"]["article_id"]] = r["payload"]
            label_refs.append([r["record_id"], r["revision"]])
    by_sentiment, high_materiality = {}, {}
    for p in labels.values():
        by_sentiment[p["sentiment"]] = by_sentiment.get(p["sentiment"], 0) + 1
        if p["materiality"] == "HIGH" and p["relevance"] == "DIRECT":
            high_materiality[p["sentiment"]] = high_materiality.get(p["sentiment"], 0) + 1
    sentiment = {"labelled": len(labels), "unlabelled": len(ids) - len(labels),
                 "by_sentiment": by_sentiment, "high_materiality_direct": high_materiality,
                 "label_versions": sorted({f"{p['model']}|{p['prompt_version']}" for p in labels.values()}),
                 "labels_digest": checksum(sorted(label_refs))}
    return {"value": {"articles_observed_24h": len(ids), "per_company": per_key,
                      "sentiment_labels": sentiment},
            "coverage": {"companies_polled": len(polled), "universe_size": universe,
                         "complete": universe is not None and len(polled) >= universe},
            "note": "counts only; no sentiment, no direction",
            # Article refs are summarised by a digest to keep the payload bounded.
            "articles_digest": checksum(sorted([r["record_id"], r["revision"]] for r in articles)),
            "missing_reason": None, "inputs": [_ref(r) for r in coverage]}


def disagreement(features: dict):
    signs = {}
    for name in ("us_GSPC", "asia_N225", "asia_HSI", "gift_overnight"):
        value = features[name]["value"]
        if value is not None and value != 0:
            signs[name] = "+" if value > 0 else "-"
    if len(signs) < 2:
        return {"value": None, "signs": signs, "missing_reason": "FEWER_THAN_TWO_DIRECTIONAL_INPUTS",
                "inputs": []}
    return {"value": len(set(signs.values())) > 1, "signs": signs,
            "definition": "true when available overnight moves point in different directions",
            "missing_reason": None, "inputs": []}


def build_pre_open(observations: IntelStore, decision_time: datetime, now: datetime,
                   margin=DEFAULT_MARGIN) -> dict:
    snap = Snapshot(observations, decision_time, margin)
    features = {
        "us_GSPC": previous_session_change(snap, US_KEYS[0]),
        "us_DJI": previous_session_change(snap, US_KEYS[1]),
        "asia_N225": previous_session_change(snap, ASIA_KEYS[0]),
        "asia_HSI": previous_session_change(snap, ASIA_KEYS[1]),
        "gift_overnight": gift_overnight(snap),
        "mcx_crude": mcx_crude_move(snap),
        "events_next_72h": event_proximity(snap),
        "news_24h": news_counts(snap),
    }
    features["disagreement"] = disagreement(features)
    missing = {name: f["missing_reason"] for name, f in features.items() if f["missing_reason"]}
    payload = {"feature_version": FEATURE_VERSION, "decision_time": decision_time.isoformat(),
               "inputs_cutoff": snap.cutoff.isoformat(), "features": features,
               "missing": missing, "complete": not missing,
               "disclaimer": "descriptive context only; no prediction, no score, not used by S3"}
    inputs = sorted({(i["source"], i["record_id"], i["revision"])
                     for f in features.values() for i in f.get("inputs", [])})
    return make_record(
        FEATURE_SOURCE, f"{decision_time.isoformat()}|{FEATURE_VERSION}", payload,
        observed_at=now, collected_at=now, available_at=now, collection_mode="DERIVED",
        quality_flags=[f"MISSING_{n}" for n in sorted(missing)],
        provenance={"method": "derived", "feature_version": FEATURE_VERSION,
                    "inputs": [list(i) for i in inputs]})


def feature_store(data_dir: Path, quiet_guard=None) -> IntelStore:
    return IntelStore(Path(data_dir) / "features", quiet_guard=quiet_guard)
