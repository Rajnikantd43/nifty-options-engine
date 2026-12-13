"""Build DecisionProposals from recorded sessions (offline, advisory, never sent).

One specialist is wired today: the FROZEN production engine, read from its own
journal (signals.csv) for the same cycle. Its historical evidence is negative
(about -0.15R per trade on real option prices), so by default every would-be buy
becomes NO_TRADE with STRATEGY_REJECTED_HISTORICAL while the full trade plan is kept
in `extra["would_buy"]`. NO_TRADE is the default, not the exception.

    python -m research.decision.propose 2026-10-16 [--no-evidence-gate] [--charts]

Writes data/research/decisions/<day>.jsonl (one proposal per recorded cycle) and a
summary line per reason. Reads only local files; no broker or AI calls.
"""

import argparse
import csv
import json
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.decision.option_execution import EXECUTABLE, buy_hurdle, check_quote  # noqa: E402
from research.decision.proposal import DecisionProposal, EvidenceStatus, Levels, Signal  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ENGINE_ID = "ENGINE-FROZEN"
ENGINE_EVIDENCE = EvidenceStatus.REJECTED_HISTORICAL
HORIZONS = (15, 30, 60)
HURDLE_HORIZON = 30
ENGINE_INVALIDATION = ("underlying trades through the engine stop",
                       "engine exit rule fires (structure, VWAP, momentum, time)",
                       "quote becomes stale, crossed or wider than the spread limit")


def _f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


ENTRY_DECISIONS = ("BUY_CALL_ALERT", "BUY_PUT_ALERT")


def engine_rows(day_dir: Path) -> dict[str, dict]:
    """signals.csv row per cycle minute (YYYY-MM-DDTHH:MM). A cycle can journal two rows
    (an exit, then a new entry in the same minute: 8 Oct 12:40, 14 Oct 13:50); the
    entry decision is the one that answers "what would we buy now", so it wins."""
    path = day_dir / "signals.csv"
    if not path.exists():
        return {}
    csv.field_size_limit(10**9)
    out: dict[str, dict] = {}
    with open(path, newline="", encoding="utf-8") as handle:
        for r in csv.DictReader(handle):
            key = r["timestamp"][:16]
            if key not in out or r.get("final_decision") in ENTRY_DECISIONS \
                    or out[key].get("final_decision") not in ENTRY_DECISIONS:
                out[key] = r
    return out


def _leg_for(chain, choice):
    for strike in chain.strikes:
        for leg in (strike.call, strike.put):
            if leg is not None and leg.instrument_key == choice.instrument_key:
                return leg
    return None


def build(snapshot, row, run_id, evidence_gate=True) -> DecisionProposal:
    """One validated proposal for one snapshot and the engine's row for that cycle."""
    from app.market_data.models import Candidate, Direction
    from app.options import contract_selector

    inputs, settings = snapshot.inputs, snapshot.settings
    base = dict(run_id=run_id, cycle_id=snapshot.cycle_time, forecast_id=None,
                snapshot_id=snapshot.snapshot_id, as_of=snapshot.as_of.isoformat(),
                regime=(row or {}).get("regime") or "UNKNOWN", regime_confidence=(row or {}).get("confidence"),
                strategy_id=ENGINE_ID, strategy_version=f"recorded-settings-{snapshot.snapshot_id[:6]}",
                evidence_status=ENGINE_EVIDENCE, horizons_minutes=HORIZONS,
                feature_refs=(f"decision_inputs.csv@{snapshot.cycle_time}", "signals.csv"))

    def abstain(*reasons, explanation="", extra=None):
        return DecisionProposal(signal=Signal.NO_TRADE, reasons=tuple(reasons), explanation=explanation,
                                extra=extra or {}, **base).validate()

    if not inputs.health.may_signal:
        return abstain("HEALTH_BLOCKED", explanation="; ".join(inputs.health.blocking_reasons))
    if row is None:
        return abstain("NO_CANDIDATE", explanation="no engine journal row for this cycle")
    candidate = row.get("candidate")
    if candidate not in (Candidate.CALL_CANDIDATE.value, Candidate.PUT_CANDIDATE.value):
        return abstain("NO_CANDIDATE", explanation=row.get("risk_reasons") or "engine candidate NO_TRADE")
    if row.get("final_decision") in ("HOLD", "EXIT_ALERT"):
        return abstain("POSITION_OPEN", explanation=f"engine managing an open position ({row.get('final_decision')})")
    direction = Direction.CALL if candidate == Candidate.CALL_CANDIDATE.value else Direction.PUT
    spot = inputs.spot
    choice, rejections = contract_selector.select(direction, spot, inputs.option_chain, settings)
    if choice is None:
        return abstain("NO_CONTRACT", explanation="; ".join(rejections[:3]))
    quote = check_quote(_leg_for(inputs.option_chain, choice), inputs.option_chain.fetched_at, snapshot.as_of,
                        settings.feed.option_chain_stale_seconds, settings.risk.max_acceptable_spread_percent)
    extra = {"quote": quote.to_dict(), "engine_final": row.get("final_decision"),
             "engine_risk_reasons": row.get("risk_reasons")}
    if quote.status != EXECUTABLE:
        return abstain(f"QUOTE_{quote.status}", explanation=f"{choice.trading_symbol}: quote {quote.status}", extra=extra)
    hurdle = buy_hurdle(quote, snapshot.lot_size, HURDLE_HORIZON, settings)
    extra["hurdle"] = hurdle.to_dict()
    if hurdle.status != "OK":
        return abstain("GREEKS_MISSING", explanation=hurdle.reason or "", extra=extra)
    stop, target = _f(row.get("stop")), _f(row.get("target1"))
    sign = 1 if direction is Direction.CALL else -1
    if (stop is None or target is None) and row.get("final_decision") not in ("BUY_CALL_ALERT", "BUY_PUT_ALERT"):
        return abstain("ENGINE_FILTERED", explanation="blocked before a plan was made: "
                       + (row.get("risk_reasons") or row.get("ai_decision") or row.get("final_decision") or ""),
                       extra=extra)
    if stop is None or target is None or (spot - stop) * sign <= 0 or (target - spot) * sign <= 0:
        return abstain("PLAN_INCONSISTENT", explanation=f"engine stop {stop} / target {target} vs spot {spot}",
                       extra=extra)
    delta = abs(quote.delta)
    move_to_target, move_to_stop = abs(target - spot), abs(spot - stop)
    option = Levels(entry=quote.ask, stop=quote.ask - delta * move_to_stop, target=quote.ask + delta * move_to_target)
    if option.stop <= 0:
        return abstain("PLAN_INCONSISTENT", explanation="modelled option stop at or below zero", extra=extra)
    friction = hurdle.cost_per_unit
    reward = delta * move_to_target - friction
    risk = delta * move_to_stop + friction
    plan = dict(
        instrument_key=choice.instrument_key, trading_symbol=choice.trading_symbol, expiry=choice.expiry,
        strike=choice.strike, option_type=choice.option_type.value, lot_size=snapshot.lot_size,
        quote_time=inputs.option_chain.fetched_at.isoformat(), bid=quote.bid, ask=quote.ask, spread=quote.spread,
        underlying=Levels(entry=spot, stop=stop, target=target), option=option,
        reward_risk_after_costs=reward / risk if risk > 0 else None, cost_hurdle_points=hurdle.underlying_points,
        invalidation=ENGINE_INVALIDATION,
        supporting=tuple(s for s in (row.get("supporting_evidence") or "").split(" | ") if s),
        conflicting=tuple(s for s in (row.get("conflicting_evidence") or "").split(" | ") if s))
    extra["would_buy"] = {k: (v.__dict__ if isinstance(v, Levels) else v) for k, v in plan.items()}
    if move_to_target <= hurdle.underlying_points:
        return abstain("TARGET_BELOW_COST_HURDLE",
                       explanation=f"target {move_to_target:.1f} pts <= {HURDLE_HORIZON}-min cost hurdle "
                                   f"{hurdle.underlying_points:.1f} pts", extra=extra)
    if row.get("final_decision") not in ("BUY_CALL_ALERT", "BUY_PUT_ALERT"):
        return abstain("ENGINE_FILTERED", explanation=row.get("risk_reasons") or row.get("final_decision") or "",
                       extra=extra)
    if evidence_gate and ENGINE_EVIDENCE is EvidenceStatus.REJECTED_HISTORICAL:
        return abstain("STRATEGY_REJECTED_HISTORICAL",
                       explanation="frozen engine: about -0.15R/trade on real option history; plan kept in extra",
                       extra=extra)
    signal = Signal.BUY_CE if direction is Direction.CALL else Signal.BUY_PE
    return DecisionProposal(signal=signal, explanation="frozen engine entry (no positive evidence)",
                            extra=extra, **plan, **base).validate()


def chart(proposal: DecisionProposal, out: Path) -> bool:
    """Annotated chart via the existing closed-bar renderer (local data only)."""
    plan = proposal.extra.get("would_buy")
    if not plan:
        return False
    u = plan["underlying"]
    clock = proposal.as_of[11:16]
    command = [sys.executable, str(ROOT / "scripts" / "claude_chart_snapshot.py"), proposal.as_of[:10],
               "--as-of", clock, "--structure", "--direction", "LONG" if plan["option_type"] == "CE" else "SHORT",
               "--entry", str(u["entry"]), "--stop", str(u["stop"]), "--target", str(u["target"]),
               "--entry-time", clock, "--out", str(out)]
    return subprocess.run(command, cwd=ROOT, capture_output=True, timeout=120).returncode == 0


def run_day(day: date, evidence_gate=True, charts=False, out_root=None):
    from app.config.settings import load_settings
    from research.decision.snapshot import load_snapshots
    settings = load_settings()
    day_dir = settings.storage.data_path() / day.isoformat()
    rows = engine_rows(day_dir)
    out_dir = Path(out_root or settings.storage.research_path() / "decisions")
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"decision-{day.isoformat()}-{'gated' if evidence_gate else 'ungated'}"
    proposals, errors, reasons = [], [], Counter()
    for snapshot, error in load_snapshots(settings, day):
        if error:
            errors.append(error)
            reasons["LOOKAHEAD_REJECTED" if "LookAhead" in error[2] else "NO_SNAPSHOT"] += 1
            continue
        proposal = build(snapshot, rows.get(snapshot.cycle_time[:16]), run_id, evidence_gate)
        proposals.append(proposal)
        reasons.update(proposal.reasons or (proposal.signal.value,))
    path = out_dir / f"{day.isoformat()}{'' if evidence_gate else '-ungated'}.jsonl"
    temporary = path.with_suffix(".tmp")
    temporary.write_text("".join(p.to_json() + "\n" for p in proposals), encoding="utf-8")
    temporary.replace(path)
    drawn = 0
    if charts:
        chart_dir = out_dir / day.isoformat()
        chart_dir.mkdir(exist_ok=True)
        for p in proposals:
            if p.extra.get("would_buy"):
                drawn += chart(p, chart_dir / f"proposal_{p.as_of[11:16].replace(':', '')}.png")
    return {"day": day.isoformat(), "proposals": len(proposals), "snapshot_errors": len(errors),
            "reasons": dict(reasons), "path": str(path), "charts": drawn, "errors": errors[:3]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("day")
    parser.add_argument("--no-evidence-gate", action="store_true")
    parser.add_argument("--charts", action="store_true")
    args = parser.parse_args(argv)
    import logging
    logging.disable(logging.CRITICAL)              # CLI only: never silence logging for importers
    print(json.dumps(run_day(date.fromisoformat(args.day), not args.no_evidence_gate, args.charts), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
