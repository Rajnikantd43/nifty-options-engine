"""Daily postmortem: why each paper trade won or lost, and what blocked setups did.

Report-only. It reads the day's journals, shadow reports and intel context and
writes a Markdown + JSON report under data/research/postmortems/. It never edits
journals, settings, rules or thresholds: lessons become proposals that must be
pre-registered and tested out-of-sample before anyone changes a rule.

Rules agreed with Codex (STRATEGY_LAB, 2026-10-12):
* run only after the session's final shutdown flush (counts must be final);
* scheduled 5-minute cycles are reported separately from intracycle events;
* position size is shown, so a larger loss is not mistaken for a worse signal;
* blocked-signal causes overlap and what-ifs overlap in time: never add them up
  as if they were independent trades;
* news supplied to shadow reviewers is listed with its relevance labels; it is
  never credited with an outcome;
* cause labels are heuristics from the recorded path, not proven causes.
"""

import csv
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

SESSION_END = dtime(15, 30)
UNDERLYING = "NSE_INDEX|Nifty 50"
CLUSTER_GAP_MINUTES = 15


class NotFinal(RuntimeError):
    """The session for this day has not finished flushing its records."""


def _rows(path: Path):
    if not path.exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _f(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _t(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def ensure_final(data_dir: Path, day: date, now: datetime) -> str:
    """'FINAL' when the day is safely over, else raise NotFinal."""
    status_path = Path(data_dir) / "runtime_status.json"
    if day < now.date():
        return "FINAL"
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise NotFinal("runtime status unreadable; cannot confirm the session has shut down") from None
    stamp = _t(status.get("timestamp"))
    if status.get("running") is not False or stamp is None or stamp.date() != day:
        raise NotFinal("today's session has not recorded its final shutdown yet")
    return "FINAL"


# ------------------------------------------------------------------ trades
@dataclass
class TradeReview:
    position_id: str
    symbol: str
    direction: str
    lots: int
    quantity: int
    opened_at: str
    closed_at: str | None
    entry_premium: float | None
    exit_premium: float | None
    net: float | None
    exit_reason: str
    entry_spot: float | None
    exit_spot: float | None
    stop: float | None
    target1: float | None
    best_premium: float | None
    worst_premium: float | None
    max_adverse_spot: float | None
    max_favourable_spot: float | None
    first_move: str
    after_exit: dict
    entry_context: dict
    shadow_context: dict
    news_context: list
    causes: list = field(default_factory=list)


def _final_trades(day_dir: Path):
    latest = {}
    for row in _rows(day_dir / "paper_trades.csv"):
        latest[row["position_id"]] = row
    return [r for r in latest.values() if r.get("status") == "CLOSED"]


def _minute_bars(day_dir: Path):
    bars = []
    for row in _rows(day_dir / "candles_1m.csv"):
        if row.get("instrument_key") == UNDERLYING and row.get("closed", "true") == "true":
            start = _t(row["timestamp"])
            if start:
                bars.append((start, _f(row["high"]), _f(row["low"]), _f(row["close"])))
    return sorted(bars)


def _path_stats(direction, entry_spot, opened, closed, bars):
    """Spot excursion while open, in points, signed so + is favourable."""
    sign = -1 if direction == "PUT" else 1
    inside = [b for b in bars if opened <= b[0] and b[0] + timedelta(minutes=1) <= closed]
    if not inside or entry_spot is None:
        return None, None, "UNKNOWN"
    favourable = max(sign * ((b[2] if sign < 0 else b[1]) - entry_spot) for b in inside)
    adverse = min(sign * ((b[1] if sign < 0 else b[2]) - entry_spot) for b in inside)
    first = "UNKNOWN"
    for b in inside:
        fav = sign * ((b[2] if sign < 0 else b[1]) - entry_spot)
        adv = sign * ((b[1] if sign < 0 else b[2]) - entry_spot)
        if adv <= -10 and fav >= 10:
            first = "AMBIGUOUS"
            break
        if adv <= -10 and fav < 10:
            first = "AGAINST"
            break
        if fav >= 10 and adv > -10:
            first = "WITH"
            break
    return round(-adverse, 2), round(favourable, 2), first


def _after_exit(direction, closed, stop, target, bars, day):
    """Did spot reach the trade's target (or its stop) after the exit, before 15:30?"""
    end = datetime.combine(day, SESSION_END, closed.tzinfo)
    after = [b for b in bars if closed <= b[0] < end]
    hit_target = hit_stop = None
    for b in after:
        high, low = b[1], b[2]
        reached_target = target is not None and (low <= target if direction == "PUT" else high >= target)
        reached_stop = stop is not None and (high >= stop if direction == "PUT" else low <= stop)
        if reached_target and hit_target is None:
            hit_target = b[0]
        if reached_stop and hit_stop is None:
            hit_stop = b[0]
    first = None
    if hit_target and hit_target == hit_stop:
        first = "AMBIGUOUS"
    elif hit_target and (hit_stop is None or hit_target < hit_stop):
        first = "TARGET"
    elif hit_stop:
        first = "STOP"
    return {"target_reached_at": hit_target.isoformat() if hit_target else None,
            "original_stop_reached_at": hit_stop.isoformat() if hit_stop else None,
            "first_after_exit": first}


def _entry_signal(day_dir, opened):
    # The entry row and the position's opened_at are stamped separately; match the
    # BUY_ row nearest to the open within a minute either side.
    best, gap = None, None
    for row in _rows(day_dir / "signals.csv"):
        stamp = _t(row["timestamp"])
        if stamp and row["final_decision"].startswith("BUY_"):
            distance = abs((stamp - opened).total_seconds())
            if distance <= 60 and (gap is None or distance < gap):
                best, gap = row, distance
    if not best:
        return {}
    split = lambda s: [x.strip() for x in (s or "").split("|") if x.strip()]
    return {"cycle": best["timestamp"], "regime": best["regime"], "structure": best["structure"],
            "bullish_score": _f(best["bullish_score"]), "bearish_score": _f(best["bearish_score"]),
            "ai_decision": best["ai_decision"], "ai_confidence": best["ai_confidence"],
            "reward_risk": _f(best["reward_risk"]), "supporting": split(best["supporting_evidence"]),
            "conflicting": split(best["conflicting_evidence"])}


def _shadow_at(shadow_dir: Path, opened: datetime):
    """Latest shadow report at or before entry, and the latest completed challenger/debate."""
    reports = []
    for path in sorted(shadow_dir.glob("cycle-*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        stamp = _t(doc.get("snapshot_time"))
        if stamp and stamp <= opened:
            reports.append(doc)
    if not reports:
        return {}, []
    last = reports[-1]
    challenger = next(((d["snapshot_time"], d["challenger"]["review"]) for d in reversed(reports)
                       if (d.get("challenger") or {}).get("status") == "AVAILABLE"), None)
    debate = next(((d["snapshot_time"], d["debate"]["master"]["summary"]) for d in reversed(reports)
                   if (d.get("debate") or {}).get("status") == "AVAILABLE"), None)
    day_reviews = []
    for path in sorted(shadow_dir.glob("cycle-*.json")):
        try:
            ch_doc = json.loads(path.read_text(encoding="utf-8")).get("challenger") or {}
        except (OSError, ValueError):
            continue
        if ch_doc.get("status") == "AVAILABLE":
            day_reviews.append((ch_doc.get("review") or {}).get("decision"))
    base_rate = {"reviews": len(day_reviews), "no_trade": sum(d == "NO_TRADE" for d in day_reviews)}
    agents = {a["name"]: f"{a['status']}: {a['summary']}"
              for a in (last.get("shadow_agents") or {}).get("alerts", [])}
    news = (last.get("evidence") or {}).get("intel_context") or {}
    items = [{"headline": i.get("headline"), "source": i.get("source"), "sentiment": i.get("sentiment"),
              "relevance": i.get("relevance"), "materiality": i.get("materiality"),
              "relevant_label": i.get("relevance") == "DIRECT" and i.get("materiality") in ("HIGH", "MEDIUM")}
             for i in news.get("items", [])]
    context = {
        "report": last.get("snapshot_time"),
        "challenger": {"at": challenger[0], "decision": challenger[1].get("decision"),
                       "confidence": challenger[1].get("confidence"),
                       "conflicting": (challenger[1].get("conflicting_reasons") or [])[:3]} if challenger else None,
        "debate": {"at": debate[0], "summary": debate[1]} if debate else None,
        "challenger_base_rate": base_rate,
        "predictor": (last.get("prediction") or {}).get("status"),
        "agents": agents,
    }
    return context, items


def _causes(t: TradeReview):
    """Heuristic cause labels from the recorded path. Not proven causes."""
    causes = []
    won = (t.net or 0) > 0
    if t.first_move == "AGAINST":
        causes.append("ENTRY_TIMING: spot moved >=10 pts against the position before 10 pts in favour")
    if not won and t.after_exit.get("first_after_exit") == "TARGET":
        if t.exit_reason == "STOP_LOSS":
            causes.append("STOP_TOO_TIGHT_OR_EARLY: target was reached later in the session after the stop")
        else:
            causes.append(f"EXIT_TOO_EARLY: exited on {t.exit_reason}; target reached later before the original stop")
    if not won and t.after_exit.get("first_after_exit") == "STOP":
        causes.append("PATH_RISK: original spot stop reached before any later target in observed post-exit bars")
    elif not won and t.after_exit.get("first_after_exit") == "AMBIGUOUS":
        causes.append("PATH_UNCERTAIN: stop and target touched in the same minute; order is unknown")
    elif not won and not t.after_exit.get("target_reached_at"):
        causes.append("TARGET_UNOBSERVED: target not observed in available post-exit bars; missing data may limit coverage")
    ctx = t.entry_context
    if ctx.get("regime") in ("RANGE", "UNCERTAIN"):
        causes.append(f"REGIME: entered in a {ctx['regime']} regime")
    if len(ctx.get("conflicting") or []) >= 2:
        causes.append(f"CONFLICTING_EVIDENCE: {len(ctx['conflicting'])} conflicting items at entry")
    ch = (t.shadow_context or {}).get("challenger")
    if ch and ch.get("decision") == "NO_TRADE" and t.direction in ("PUT", "CALL"):
        base = (t.shadow_context or {}).get("challenger_base_rate") or {}
        n, no = base.get("reviews", 0), base.get("no_trade", 0)
        if n and no == n:
            # A reviewer that never says anything else carries no information.
            causes.append(f"CHALLENGER_DISSENT_UNINFORMATIVE: challenger said NO_TRADE at {ch['at'][11:16]}, "
                          f"but it said NO_TRADE in all {n} reviews today")
        else:
            causes.append(f"CHALLENGER_DISSENT: challenger said NO_TRADE at {ch['at'][11:16]} "
                          f"(NO_TRADE in {no} of {n} reviews today)")
    if t.lots and t.lots > 1:
        causes.append(f"SIZE: {t.lots} lots; P&L magnitude depends on position size, not only signal quality")
    return causes or ["NO_CLEAR_CAUSE"]


def review_trades(day_dir: Path, shadow_dir: Path, day: date):
    bars = _minute_bars(day_dir)
    out = []
    for row in _final_trades(day_dir):
        opened, closed = _t(row["opened_at"]), _t(row["closed_at"])
        if not opened or not closed:
            continue
        direction = row["direction"]
        adverse, favourable, first = _path_stats(direction, _f(row["entry_spot"]), opened, closed, bars)
        updates = [u for u in _rows(day_dir / "position_updates.csv")
                   if (s := _t(u["timestamp"])) and opened <= s <= closed]
        premiums = [p for p in (_f(u["premium"]) for u in updates) if p is not None]
        shadow, news = _shadow_at(shadow_dir, opened)
        review = TradeReview(
            position_id=row["position_id"], symbol=row["trading_symbol"], direction=direction,
            lots=int(_f(row["lots"]) or 0), quantity=int(_f(row["quantity"]) or 0),
            opened_at=row["opened_at"], closed_at=row["closed_at"],
            entry_premium=_f(row["entry_premium"]), exit_premium=_f(row["exit_premium"]),
            net=_f(row["total_pnl"]), exit_reason=row["exit_reason"],
            entry_spot=_f(row["entry_spot"]), exit_spot=_f(row["exit_spot"]),
            stop=_f(row["stop"]), target1=_f(row["target1"]),
            best_premium=max(premiums) if premiums else _f(row.get("highest_premium")),
            worst_premium=min(premiums) if premiums else None,
            max_adverse_spot=adverse, max_favourable_spot=favourable, first_move=first,
            after_exit=_after_exit(direction, closed, _f(row["stop"]), _f(row["target1"]), bars, day),
            entry_context=_entry_signal(day_dir, opened), shadow_context=shadow, news_context=news)
        review.causes = _causes(review)
        out.append(review)
    return out


# ---------------------------------------------------------- blocked what-ifs
def review_blocked(day_dir: Path):
    rows = _rows(day_dir / "blocked_outcomes.csv")
    by_stage = defaultdict(Counter)
    episodes, last_seen = [], {}
    for row in sorted(rows, key=lambda r: r["decided_at"]):
        by_stage[row["stage"]][row["outcome"]] += 1
        stamp, key = _t(row["decided_at"]), (row["direction"],)
        prev = last_seen.get(key)
        if prev is None or (stamp - prev[0]).total_seconds() > CLUSTER_GAP_MINUTES * 60:
            episodes.append({"start": row["decided_at"], "direction": row["direction"], "rows": 0,
                             "outcomes": Counter()})
            prev = (stamp, len(episodes) - 1)
        episodes[prev[1]]["rows"] += 1
        episodes[prev[1]]["outcomes"][row["outcome"]] += 1
        last_seen[key] = (stamp, prev[1])
    return {"rows": len(rows),
            "by_stage": {stage: dict(c) for stage, c in by_stage.items()},
            "episodes": [dict(e, outcomes=dict(e["outcomes"])) for e in episodes],
            "caution": ("Blocked rows overlap in time and in cause; they are what-ifs on the same moves, "
                        "not independent trades. Never sum them into a P&L.")}


def review_cycles(day_dir: Path):
    rows = _rows(day_dir / "signals.csv")
    by_candle = defaultdict(list)
    for row in rows:
        by_candle[row["candle_start"]].append(row)
    intracycle = [r for group in by_candle.values() for r in group[1:]]
    return {"scheduled_cycles": len(by_candle), "signal_rows": len(rows),
            "intracycle_events": [{"at": r["timestamp"], "decision": r["final_decision"]} for r in intracycle],
            "final_decisions": dict(Counter(r["final_decision"] for r in rows))}


def review_s3(day_dir: Path):
    out = {}
    for name in ("s3_forward.csv", "s3ltp_forward.csv"):
        rows = _rows(day_dir / name)
        final = [r for r in rows if r.get("status") != "OPEN"]
        if final:
            r = final[-1]
            out[name.split("_")[0].upper().replace("S3LTP", "S3-LTP")] = {
                "status": r["status"], "reason": r["reason"], "net": _f(r.get("net")),
                "exit_quality": r.get("exit_quality")}
    return out


# ----------------------------------------------------------------- output
def build(data_dir: Path, day: date, now: datetime):
    finality = ensure_final(data_dir, day, now)
    day_dir = Path(data_dir) / day.isoformat()
    trades = review_trades(day_dir, Path(data_dir) / "shadow_agents" / day.isoformat(), day)
    return {"day": day.isoformat(), "generated_at": now.isoformat(), "finality": finality,
            "mode": "REPORT_ONLY: no rule, threshold or setting is changed by this report",
            "cycles": review_cycles(day_dir), "trades": [t.__dict__ for t in trades],
            "engine_net": round(sum(t.net or 0 for t in trades), 2),
            "s3": review_s3(day_dir), "blocked": review_blocked(day_dir),
            "cause_counts": dict(Counter(c.split(":")[0] for t in trades for c in t.causes))}


def render(report) -> str:
    L = [f"# Postmortem {report['day']}", "",
         f"_{report['mode']}. Generated {report['generated_at'][:16]} from final records ({report['finality']})._", "",
         "## Results (separate experiments; do not combine)", ""]
    for name, s in report["s3"].items():
        L.append(f"- **{name}**: {s['status']} {s['reason']} net {s['net'] if s['net'] is not None else '—'}")
    L.append(f"- **Engine**: {len(report['trades'])} closed trade(s), net ₹{report['engine_net']:,.2f}")
    c = report["cycles"]
    L += ["", f"Scheduled cycles: {c['scheduled_cycles']} · signal rows: {c['signal_rows']} · "
              f"intracycle events: {len(c['intracycle_events'])} "
              f"({', '.join(e['at'][11:19] + ' ' + e['decision'] for e in c['intracycle_events']) or 'none'})", ""]
    for i, t in enumerate(report["trades"], 1):
        ctx, sh, ae = t["entry_context"], t["shadow_context"] or {}, t["after_exit"]
        L += [f"## Trade {i}: {t['symbol']} · {t['lots']} lot(s) / {t['quantity']} units", "",
              f"- {t['opened_at'][11:19]} → {t['closed_at'][11:19]} · premium {t['entry_premium']} → {t['exit_premium']} "
              f"· **{t['exit_reason']}** · net **₹{t['net']:,.2f}**",
              f"- Spot {t['entry_spot']} → {t['exit_spot']}; stop {t['stop']}, target {t['target1']}",
              f"- While open: best premium {t['best_premium']}, worst {t['worst_premium']}; spot max against "
              f"{t['max_adverse_spot']} pts, max in favour {t['max_favourable_spot']} pts; first move: **{t['first_move']}**",
              f"- After exit: target reached {ae['target_reached_at'][11:16] if ae['target_reached_at'] else 'no'}; "
              f"original stop reached {ae['original_stop_reached_at'][11:16] if ae['original_stop_reached_at'] else 'no'}; "
              f"first: **{ae['first_after_exit'] or 'neither'}**",
              f"- At entry: regime {ctx.get('regime')}, structure {ctx.get('structure')}, scores "
              f"{ctx.get('bullish_score')}/{ctx.get('bearish_score')}, AI {ctx.get('ai_decision')} ({ctx.get('ai_confidence')}), "
              f"R:R {ctx.get('reward_risk')}",
              f"- Conflicting evidence at entry: {'; '.join(ctx.get('conflicting') or []) or 'none'}"]
        if sh:
            ch, db = sh.get("challenger"), sh.get("debate")
            L.append(f"- Shadow: challenger {ch['decision'] + ' (' + ch['confidence'] + ') at ' + ch['at'][11:16] if ch else 'none'}; "
                     f"debate {db['summary'] + ' at ' + db['at'][11:16] if db else 'none'}; predictor {sh.get('predictor')}")
        if t["news_context"]:
            relevant = [n for n in t["news_context"] if n["relevant_label"]]
            L.append(f"- News supplied to shadow reviewers: {len(t['news_context'])} items, "
                     f"{len(relevant)} labelled DIRECT + HIGH/MEDIUM (labels unvalidated; not credited with the outcome)")
            for n in relevant[:3]:
                L.append(f"  - {n['sentiment']} · {n['headline'][:100]}")
        L += ["", "**Likely causes (heuristic, not proven):**", *[f"- {x}" for x in t["causes"]], ""]
    b = report["blocked"]
    L += ["## Blocked setups — what-ifs", "", f"_{b['caution']}_", "",
          f"{b['rows']} what-if rows in {len(b['episodes'])} episode(s):", ""]
    for e in b["episodes"]:
        L.append(f"- {e['start'][11:16]} {e['direction']}: {e['rows']} rows → {e['outcomes']}")
    L += ["", "By stage: " + "; ".join(f"{k} {v}" for k, v in b["by_stage"].items()), "",
          "## Lessons → proposals (not applied)", "",
          "Patterns need several days before any rule change. Recurring causes across the weekly",
          "summary become pre-registered hypotheses, tested out-of-sample, then owner-approved.", ""]
    return "\n".join(L)


def write(data_dir: Path, day: date, now: datetime):
    report = build(data_dir, day, now)
    folder = Path(data_dir) / "research" / "postmortems"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{day.isoformat()}.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    md = folder / f"{day.isoformat()}.md"
    md.write_text(render(report), encoding="utf-8")
    return md, report


def weekly(data_dir: Path, days: int = 7, today: date | None = None):
    """Cause counts and engine net over the latest N postmortems."""
    folder = Path(data_dir) / "research" / "postmortems"
    reports = sorted(folder.glob("????-??-??.json"))[-days:]
    causes, net, trades = Counter(), 0.0, 0
    for path in reports:
        doc = json.loads(path.read_text(encoding="utf-8"))
        causes.update(doc.get("cause_counts", {}))
        net += doc.get("engine_net", 0)
        trades += len(doc.get("trades", []))
    return {"days": [p.stem for p in reports], "trades": trades, "engine_net": round(net, 2),
            "cause_counts": dict(causes)}
