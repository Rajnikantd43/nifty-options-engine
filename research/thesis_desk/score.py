"""Nightly scorer for the thesis desk. Labels are fixed here, before any result is seen.

1. Assessment: a CALL bias is right when the index rises more than 10 pts over the
   record's own expiry window, PUT when it falls more than 10, NEUTRAL when it moves
   no more than 25 either way (the claude_desk_score convention). Windows that run
   past the last real bar (15:10) are UNRESOLVED.
2. Trigger timing per entry: LATE when at least half of the favourable move (record
   written -> best price within 60 min of entry) had already happened at entry;
   EARLY when the price first went at least half the risk against the entry within
   30 min; otherwise TIMELY.
3. Invalidation / stand-down: SAVED when the original direction would have lost more
   than the 9 pt cost over the next 30 min, PREMATURE when it would have gained more
   than the cost, else NEUTRAL.
4. Inputs: the FULL arm against the PRICE_ONLY arm on the same cycles.
5. Loss cause per losing trade: DATA when the entry record listed missing or stale
   inputs; EXECUTION when a stopped trade's target was reached within 60 min after the
   stop; otherwise THESIS.
6. Value: net index points (after the 9 pt cost per trade) against the engine's paper
   trades on the same day (index points, same cost) and against no trade (0).

    python -m research.thesis_desk.score --day 2026-11-02 [--root DIR]
"""

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path

from app.config.settings import load_settings
from app.utils.durable_artifacts import atomic_json
from research.thesis_desk.evidence import BAR, COST_POINTS, Sources, _rows, closed_bars

ARMS = ("full", "price_only")
REPORTS = Path(__file__).resolve().parents[2] / "research" / "reports" / "thesis_desk"
LAST_BAR_END = "15:10"
FIRST_REVIEW_BAR_END = "09:20"
MIN_COVERAGE = 0.8      # an arm session counts toward the verdict only with >= 80% of expected reviews
SCHEDULED_BARS = 71     # closed 5m bars ending 09:20 .. 15:10 in a full session
MIN_BAR_SHARE = 0.95    # market data completeness required for a session to count


def _jsonl(path):
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class Path_:
    """Closed bars of the day with helpers to look forward from a time."""

    def __init__(self, bars):
        self.bars = bars
        self.ends = [b["start"] + BAR for b in bars]

    def close_at(self, at):
        best = None
        for end, bar in zip(self.ends, self.bars):
            if end <= at:
                best = bar["close"]
        return best

    def window(self, start, minutes):
        stop = start + timedelta(minutes=minutes)
        return [b for end, b in zip(self.ends, self.bars) if start < end <= stop]

    def resolved(self, start, minutes):
        return bool(self.ends) and start + timedelta(minutes=minutes) <= self.ends[-1]

    def exact_move(self, at, minutes):
        """Close-to-close move from the bar closing at the observation's 5m boundary to the bar
        closing exactly `minutes` later, with every bar in between present; None otherwise."""
        first = at.replace(minute=at.minute - at.minute % 5, second=0, microsecond=0)
        closes = {end: bar["close"] for end, bar in zip(self.ends, self.bars)}
        needed = [first + timedelta(minutes=5 * i) for i in range(minutes // 5 + 1)]
        if any(end not in closes for end in needed):
            return None
        return closes[needed[-1]] - closes[needed[0]]


def assessment(records, path):
    out = {"CALL": [0, 0], "PUT": [0, 0], "NEUTRAL": [0, 0], "UNRESOLVED": 0}
    for doc in records:
        record = doc.get("record")
        if not record:
            continue
        move = path.exact_move(datetime.fromisoformat(doc["as_of"]), record["expiry_minutes"])
        if move is None:                              # missing endpoint or interior bar
            out["UNRESOLVED"] += 1
            continue
        right = {"CALL": move > 10, "PUT": move < -10, "NEUTRAL": abs(move) <= 25}[record["bias"]]
        out[record["bias"]][0 if right else 1] += 1
    return {bias: ({"right": v[0], "wrong": v[1], "hit_rate": round(v[0] / (v[0] + v[1]), 3) if v[0] + v[1] else None}
                   if isinstance(v, list) else v) for bias, v in out.items()}


def trades(events):
    entries = {e["id"]: e for e in events if e["kind"] == "ENTRY"}
    out = []
    for exit_ in (e for e in events if e["kind"] == "EXIT"):
        entry = entries.get(exit_["position_id"])
        opened = exit_.get("opened_at") or (entry or {}).get("opened_at") or exit_["at"]
        out.append({**exit_, "opened_at": opened, "entry_event": entry})
    return out


def timing(trade, records_by_id, path, prepared):
    entry = trade["entry_event"]
    if entry is None:
        return "UNKNOWN"
    sign = 1 if trade["direction"] == "CALL" else -1
    opened = datetime.fromisoformat(entry["opened_at"])
    written = prepared.get(entry["record_id"])
    start = path.close_at(datetime.fromisoformat(written)) if written else None
    after = path.window(opened, 60)
    if start is None or not after:
        return "UNKNOWN"
    best = max((b["high"] if sign > 0 else -b["low"]) for b in after) * sign
    favourable = (best - start) * sign
    already = (entry["entry"] - start) * sign
    risk = abs(entry["entry"] - entry["stop"])
    early = path.window(opened, 30)
    worst = min(((b["low"] if sign > 0 else -b["high"]) for b in early), default=None)
    if favourable > 0 and already >= 0.5 * favourable:
        return "LATE"
    if worst is not None and (entry["entry"] - worst * sign) * sign >= 0.5 * risk:
        return "EARLY"
    return "TIMELY"


def stand_downs(events, records_by_id, path, prepared_direction):
    out = {"SAVED": 0, "PREMATURE": 0, "NEUTRAL": 0, "UNRESOLVED": 0}
    for event in events:
        if event["kind"] not in ("INVALIDATED", "STOOD_DOWN"):
            continue
        direction = prepared_direction.get(event["record_id"])
        raw = path.exact_move(datetime.fromisoformat(event["at"]), 30)
        if direction is None or raw is None:
            out["UNRESOLVED"] += 1
            continue
        move = raw * (1 if direction == "CALL" else -1)
        out["SAVED" if move < -COST_POINTS else "PREMATURE" if move > COST_POINTS else "NEUTRAL"] += 1
    return out


def loss_cause(trade, records, path):
    entry = trade["entry_event"]
    opened = entry and datetime.fromisoformat(entry["opened_at"])
    stale = next((doc.get("missing_or_stale") for doc in reversed(records)
                  if opened and datetime.fromisoformat(doc["as_of"]) <= opened), None)
    if stale:
        return "DATA"
    if trade["reason"] == "STOP" and entry:
        sign = 1 if trade["direction"] == "CALL" else -1
        after = path.window(datetime.fromisoformat(trade["at"]), 60)
        target = entry["target"]
        if any((b["high"] >= target) if sign > 0 else (b["low"] <= target) for b in after):
            return "EXECUTION"
    return "THESIS"


def engine_points(day_dir):
    out = []
    for row in _rows(day_dir / "paper_trades.csv"):
        try:
            entry, exit_ = float(row["entry_spot"]), float(row["exit_spot"])
        except (KeyError, ValueError):
            continue
        sign = 1 if row.get("direction") == "CALL" else -1
        out.append(round((exit_ - entry) * sign - COST_POINTS, 2))
    return out


def score_arm(folder, path):
    records, events = _jsonl(folder / "records.jsonl"), _jsonl(folder / "events.jsonl")
    prepared = {e["record_id"]: e["at"] for e in events if e["kind"] == "PREPARED"}
    direction = {e["record_id"]: e["direction"] for e in events if e["kind"] == "PREPARED"}
    done = trades(events)
    for trade in done:
        trade["timing"] = timing(trade, None, path, prepared)
        if trade["net_points"] < 0:
            trade["loss_cause"] = loss_cause(trade, records, path)
    kinds = {}
    for event in events:
        kinds[event["kind"]] = kinds.get(event["kind"], 0) + 1
    outcomes = {}
    for doc in records:
        outcomes[doc.get("outcome")] = outcomes.get(doc.get("outcome"), 0) + 1
    net = [t["net_points"] for t in done]
    return {"records": len(records), "ai_failures": sum(1 for d in records if d.get("record") is None),
            "outcomes": outcomes, "events": kinds, "assessment": assessment(records, path),
            "trades": [{k: t.get(k) for k in ("direction", "opened_at", "at", "entry", "exit", "reason",
                                              "net_points", "timing", "loss_cause")} for t in done],
            "net_points": round(sum(net), 2), "wins": sum(1 for n in net if n > 0), "trade_count": len(net),
            "stand_downs": stand_downs(events, None, path, direction),
            "flips_rejected": kinds.get("FLIP_REJECTED", 0)}


def score_day(day, root, day_dir):
    sources = Sources(day_dir)
    bars = [b for b in closed_bars(sources, day, datetime.fromisoformat(f"{day}T15:30:00+05:30"))
            if (b["start"] + BAR).strftime("%H:%M") <= LAST_BAR_END]
    path = Path_(bars)
    arms = {arm: score_arm(root / arm, path) for arm in ARMS if (root / arm).is_dir()}
    # Coverage: one review is expected per closed bar 09:20-15:10. Downtime, a missing AI or
    # failed cycles make a session ineligible instead of counting as a zero-point session.
    # Expected reviews come from the full scheduled session, not from the bars that happened to be
    # recorded; missing market data or a position left open at the end also make a session ineligible.
    recorded = sum(1 for b in bars if (b["start"] + BAR).strftime("%H:%M") >= FIRST_REVIEW_BAR_END)
    complete = recorded >= MIN_BAR_SHARE * SCHEDULED_BARS
    for arm, s in arms.items():
        valid = s["records"] - s["ai_failures"]
        s["coverage"] = round(valid / SCHEDULED_BARS, 3)
        try:
            state = json.loads((root / arm / "state.json").read_text(encoding="utf-8"))
            s["state_readable"] = isinstance(state, dict)
        except (OSError, ValueError):
            state, s["state_readable"] = {}, False   # cannot prove nothing was left open
        s["unresolved_at_end"] = (not s["state_readable"]) or bool(state.get("position") or state.get("pending")
                                      or s["events"].get("ENTRY_UNRESOLVED")
                                      or s["events"].get("POSITION_UNRESOLVED"))
        s["eligible"] = complete and s["coverage"] >= MIN_COVERAGE and not s["unresolved_at_end"]
    engine = engine_points(day_dir)
    return {"day": day.isoformat(), "bars": len(bars), "recorded_review_bars": recorded,
            "market_data_complete": complete, "expected_reviews": SCHEDULED_BARS, "arms": arms,
            "engine": {"trade_count": len(engine), "net_points": round(sum(engine), 2)},
            "no_trade": 0.0}


def render(result):
    lines = [f"# Thesis desk {result['day']} (shadow, paper, index points after 9 pt cost)", ""]
    engine = result["engine"]
    lines.append(f"Engine paper trades: {engine['trade_count']}, net {engine['net_points']:+.1f} pts. No trade: 0.")
    for arm, s in result["arms"].items():
        lines += ["", f"## {arm}",
                  f"- records {s['records']} (AI failures {s['ai_failures']}); coverage {s.get('coverage')}"
                  f" ({'eligible' if s.get('eligible') else 'NOT eligible: incomplete data, coverage below 80% or a position left unresolved'})",
                  f"- outcomes {s['outcomes']}",
                  f"- trades {s['trade_count']} (wins {s['wins']}), net {s['net_points']:+.1f} pts",
                  f"- assessment: " + "; ".join(
                      f"{b} {v['right']}/{v['right'] + v['wrong']}" for b, v in s["assessment"].items()
                      if isinstance(v, dict)) + f"; unresolved {s['assessment']['UNRESOLVED']}",
                  f"- invalidations/stand-downs: {s['stand_downs']}; flips rejected {s['flips_rejected']}"]
        for t in s["trades"]:
            lines.append(f"  - {t['direction']} {t['opened_at'][11:16]}->{t['at'][11:16]} {t['reason']} "
                         f"{t['net_points']:+.1f} pts, timing {t['timing']}"
                         + (f", loss cause {t['loss_cause']}" if t.get("loss_cause") else ""))
    if {"full", "price_only"} <= set(result["arms"]):
        full, price = result["arms"]["full"], result["arms"]["price_only"]
        lines += ["", f"FULL minus PRICE_ONLY: {full['net_points'] - price['net_points']:+.1f} pts "
                      "(does global/news/order flow help? one day is not evidence)"]
    lines += ["", "Verdict only after 20 sessions: beat the engine, PRICE_ONLY and no trade after costs."]
    return "\n".join(lines)


def cumulative(reports):
    """Comparison totals over the SAME sessions: days where both arms ran with enough coverage.
    Per-arm availability (eligible / ineligible days) is reported separately."""
    days = sorted(reports.glob("20*.json"))
    compare = {name: {"trades": 0, "net_points": 0.0, "daily": []} for name in (*ARMS, "engine")}
    availability = {arm: {"eligible": 0, "ineligible": 0, "missing": 0} for arm in ARMS}
    paired, corrupt = 0, []
    for path in days:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            corrupt.append(path.name)                 # one damaged report must not stop scoring
            continue
        arms = doc.get("arms", {})
        for arm in ARMS:
            s = arms.get(arm)
            key = "missing" if s is None else "eligible" if s.get("eligible") else "ineligible"
            availability[arm][key] += 1
        if not all(arms.get(arm, {}).get("eligible") for arm in ARMS):
            continue                                  # not a paired day: excluded from every total
        paired += 1
        for name, s in ((arm, arms[arm]) for arm in ARMS):
            compare[name]["trades"] += s["trade_count"]
            compare[name]["net_points"] += s["net_points"]
            compare[name]["daily"].append(s["net_points"])
        compare["engine"]["trades"] += doc["engine"]["trade_count"]
        compare["engine"]["net_points"] += doc["engine"]["net_points"]
        compare["engine"]["daily"].append(doc["engine"]["net_points"])
    for t in compare.values():
        t["net_points"] = round(t["net_points"], 2)
        t["mean_per_session"] = round(statistics.fmean(t["daily"]), 2) if t["daily"] else None
    return {"paired_sessions": paired, "compare": compare, "availability": availability,
            "unreadable_reports": corrupt}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", required=True, type=lambda s: datetime.strptime(s, "%Y-%m-%d").date())
    parser.add_argument("--root", type=Path, help="arm folders (default: data/<day>/thesis_desk)")
    parser.add_argument("--out", type=Path, default=REPORTS)
    args = parser.parse_args(argv)
    settings = load_settings()
    day_dir = settings.storage.data_path() / args.day.isoformat()
    root = args.root or day_dir / "thesis_desk"
    if not root.is_dir():
        print(f"Thesis desk: no records for {args.day} (desk did not run)")
        return 0
    result = score_day(args.day, root, day_dir)
    args.out.mkdir(parents=True, exist_ok=True)
    # Atomic replaces (with Windows retries): an interrupted write never leaves a truncated report.
    atomic_json(args.out / f"{args.day}.json", json.loads(json.dumps(result, default=str)))
    text = render(result)
    (args.out / f"{args.day}.md").write_text(text + "\n", encoding="utf-8")
    totals = cumulative(args.out)
    atomic_json(args.out / "cumulative.json", totals)
    print(text)
    summary = ", ".join(f"{name} {t['net_points']:+.1f} pts" for name, t in totals["compare"].items())
    print(f"Thesis desk: {totals['paired_sessions']} paired session(s): {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
