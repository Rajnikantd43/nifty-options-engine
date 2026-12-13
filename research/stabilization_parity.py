"""Healthy-session entry/exit parity: original vs deployed vs candidate engine.

Read-only research tool (docs/END_TO_END_ENGINE_STABILIZATION.md, Phase 2).

For every recorded day it replays the saved cycle inputs (decision_inputs.csv)
through the current decision code four times, with the recorded AI answers and
recorded per-call AI latencies (ai_decisions.csv) as fixed inputs:

  LIVE          the decision the engine actually made that day (signals.csv)
  ORIGINAL      pre-envelope semantics: AI answer used whenever it arrived,
                entry alert accepted when sent (the engine of 8-21 Oct)
  DEPLOYED      21 Oct envelope (= candidate "strict"): any AI call over the
                20 s deadline latches AI off for the run; an entry needs an SMTP
                receipt within 0.5 s (measured delivery 4.5 s, so never); the
                1-minute-bar completeness rule at commit
  CANDIDATE     "recoverable" paper policy: an AI call over 20 s refuses only
                that review (3 actionable misses in 60 min latch); entry
                authorized by a durable intent; the same 1-minute-bar rule

Infrastructure is modelled healthy (no I/O faults): this measures what each
policy does to a healthy session, not what a frozen laptop does. The copied
day folders live under --work; nothing is written to the live data tree.
Thresholds, stops, sizing and costs are the engine's own; nothing is tuned.

Usage: python -m research.stabilization_parity --data <data dir> --work <scratch dir> --out <report.json>
"""
import argparse
import csv
import io
import json
import shutil
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from app.alerts.console import ConsoleNotifier
from app.alerts.manager import AlertManager, AlertState
from app.config.settings import Settings, StorageConfig
from app.engine.analysis_engine import AnalysisEngine
from app.market_data.models import AIDecision, Candidate, HealthReport, SystemHealth
from app.replay.recorded_inputs import decode
from app.replay.replay_engine import _RecordedAIConfig, _float, _time, load_candles
from app.risk.risk_engine import DayState, RiskEngine
from app.storage.csv_store import CsvStore

FILES = ("decision_inputs.csv", "signals.csv", "candles_1m.csv", "candles_5m.csv", "position_updates.csv",
         "paper_trades.csv", "ai_decisions.csv", "option_chain.csv", "market_snapshots.csv")
AI_DEADLINE = 20.0
SMTP_SECONDS = 4.5               # measured 22 Oct outbox record, intent -> final write
RECEIPT_WINDOW = 0.5
INFRA_REASONS = ("data directory is not writable", "required remote alert delivery is unavailable",
                 "required AI review is unavailable")
# mode -> (AI deadline policy, entry-alert gate, 1-minute-bar guard at commit)
MODES = {
    "ORIGINAL": ("original", "accept", False),
    "DEPLOYED": ("strict", "receipt", True),
    "DEPLOYED_AI_LATCH_ONLY": ("strict", "accept", False),         # attribution ablation
    "DEPLOYED_SMTP_GATE_ONLY": ("original", "receipt", False),     # attribution ablation
    "MINUTE_GUARD_ONLY": ("original", "accept", True),             # attribution ablation
    "CANDIDATE": ("recoverable", "accept", True),
}


class ModelAnalyzer:
    """Recorded AI answer, made unavailable when the recorded latency misses the deadline."""

    def __init__(self, decision, latency, policy, state):
        self.decision, self.latency, self.policy, self.state = decision, latency, policy, state

    def available(self):
        return self.decision.available and not self.state.get("latched")

    def analyse(self, snapshot, signal):
        if self.policy == "original":
            return self.decision
        if self.state.get("latched"):
            return AIDecision(error=self.state["latched"], available=False)
        if self.latency is None or self.latency <= AI_DEADLINE:
            return self.decision
        if self.policy == "strict":
            self.state["latched"] = "AI_DEADLINE_LATCH"
        else:
            actionable = signal.candidate is not Candidate.NO_TRADE
            if actionable:
                misses = [t for t in self.state.setdefault("misses", []) if snapshot.timestamp - t <= timedelta(hours=1)]
                misses.append(snapshot.timestamp)
                self.state["misses"] = misses
                if len(misses) >= 3:
                    self.state["latched"] = "AI_ACTIONABLE_DEADLINE_MISSES"
        return AIDecision(error="AI_DEADLINE_MISSED", available=False)


class GateAlerts(AlertManager):
    """DEPLOYED: no SMTP receipt can arrive inside the window. Otherwise accepted."""

    def __init__(self, settings, gate):
        super().__init__(settings, [ConsoleNotifier(io.StringIO())], AlertState())
        self.gate = gate
        self.refused = 0

    def _dispatch(self, subject, body):
        entry = " SETUP" in subject.upper() or "ENTRY" in subject.upper()
        if self.gate == "receipt" and entry and SMTP_SECONDS > RECEIPT_WINDOW:
            self.refused += 1
            self._dispatch_local.results = []
            return False
        return super()._dispatch(subject, body)


def ai_latencies(store):
    rows = []
    for row in store.read("ai_decisions.csv"):
        stamp, latency = _time(row.get("timestamp")), _float(row.get("latency_seconds"))
        if stamp is not None:
            rows.append((stamp, latency, row.get("candidate") or ""))
    return sorted(rows, key=lambda r: r[0])


def nearest_latency(calls, moment):
    best = None
    for stamp, latency, _ in calls:
        if abs((stamp - moment).total_seconds()) <= 90 and (best is None or abs((stamp - moment).total_seconds())
                                                            < abs((best[0] - moment).total_seconds())):
            best = (stamp, latency)
    return best[1] if best else None


def first_slow_call(calls):
    return next((stamp for stamp, latency, _ in calls if latency is not None and latency > AI_DEADLINE), None)


def minute_gap_guard(minute_candles):
    starts = {c.start for c in minute_candles}

    def guard(snapshot):
        now = snapshot.timestamp
        minute = now.replace(second=0, microsecond=0)
        expected = {minute - timedelta(minutes=i) for i in range(1, 6)
                    if (minute - timedelta(minutes=i)).strftime("%H:%M") >= "09:15"}
        return [] if expected.issubset(starts) else ["RECENT_MINUTE_CANDLE_GAP"]
    return guard


def strip_infra(inputs):
    """22 Oct counterfactual: remove only infrastructure blocking reasons."""
    health = inputs.health
    kept = tuple(r for r in health.blocking_reasons if r not in INFRA_REASONS)
    if kept == health.blocking_reasons:
        return inputs, False
    status = SystemHealth.UNHEALTHY if kept else SystemHealth.HEALTHY
    return replace(inputs, health=replace(health, blocking_reasons=kept, status=status)), True


def replay(settings, day, mode, counterfactual):
    ai_policy, gate, guard = MODES[mode]
    store = CsvStore(settings, day)
    candles = load_candles(store, 5)
    minute = load_candles(store, 1)
    calls = ai_latencies(store)
    alerts = GateAlerts(settings, gate)
    risk = RiskEngine(settings, DayState(day=day))
    engine = AnalysisEngine(settings, risk, alerts, journal=None)
    if guard:
        engine.entry_guard = minute_gap_guard(minute)
    state = {}
    slow = first_slow_call(calls)
    if ai_policy == "strict" and slow is not None:
        state["latch_at"] = slow
    updates = sorted(store.read("position_updates.csv"), key=lambda r: r.get("timestamp") or "")
    index, out, seen, stripped = 0, [], set(), 0
    for row in store.read("decision_inputs.csv"):
        if row.get("timestamp") in seen:
            continue
        seen.add(row.get("timestamp"))
        try:
            inputs, saved, lot, ai, ai_enabled = decode(row["input_json"], settings, candles)
        except (ValueError, KeyError, TypeError):
            out.append({"t": row.get("timestamp"), "decision": "CORRUPT_INPUT"})
            break
        if counterfactual:
            inputs, changed = strip_infra(inputs)
            stripped += changed
        saved = replace(saved, ai=_RecordedAIConfig(enabled=ai_enabled, required=saved.ai.required))
        engine.settings = risk.settings = alerts.settings = saved
        risk.lot_size_override = lot
        if ai_policy == "strict" and state.get("latch_at") is not None and inputs.now >= state["latch_at"]:
            state["latched"] = "AI_DEADLINE_LATCH"   # a slow diagnostic call earlier this session
        engine.analyzer = ModelAnalyzer(ai, nearest_latency(calls, inputs.now), ai_policy, state)
        while index < len(updates):
            update = updates[index]
            stamp = _time(update.get("timestamp"))
            if stamp is not None and inputs.now is not None and stamp >= inputs.now:
                break
            index += 1
            spot = _float(update.get("spot"))
            if stamp is not None and spot is not None:
                exit_result = engine.monitor_price(stamp, spot, _float(update.get("premium")))
                if exit_result is not None:
                    out.append(record(exit_result, "INTRACYCLE"))
        result = engine.run_cycle(inputs)
        out.append(record(result, "CYCLE"))
    for update in updates[index:]:
        stamp, spot = _time(update.get("timestamp")), _float(update.get("spot"))
        if stamp is not None and spot is not None:
            exit_result = engine.monitor_price(stamp, spot, _float(update.get("premium")))
            if exit_result is not None:
                out.append(record(exit_result, "INTRACYCLE"))
    if engine.position is not None and engine.position.is_open and engine.last_snapshot is not None:
        out.append(record(engine.force_close(engine.last_snapshot), "END_OF_REPLAY"))
    trades = [{"position_id": p.position_id, "direction": str(p.direction), "strike": p.contract.strike,
               "opened_at": p.opened_at.isoformat(), "closed_at": p.closed_at.isoformat() if p.closed_at else None,
               "exit_reason": str(p.exit_reason), "net_pnl": round(p.total_pnl, 2)}
              for p in engine.closed_positions]
    return {"cycles": out, "trades": trades, "alert_refusals": alerts.refused, "infra_stripped": stripped,
            "ai_latch": state.get("latched", ""), "first_slow_ai_call": slow.isoformat() if slow else None}


def record(result, kind):
    return {"t": result.snapshot.timestamp.isoformat(), "kind": kind, "decision": str(result.decision),
            "candidate": str(result.signal.candidate) if result.signal else "",
            "notes": [n for n in result.notes][-4:]}


def live_decisions(store):
    return {row["timestamp"][:19]: row.get("final_decision") for row in store.read("signals.csv")}


def live_trades(store):
    latest = {}
    for row in store.read("paper_trades.csv"):
        latest[row["position_id"]] = row                     # newest row per position
    return [{"position_id": pid, "direction": r.get("direction"), "strike": _float(r.get("strike")),
             "opened_at": r.get("opened_at"), "closed_at": r.get("closed_at"), "exit_reason": r.get("exit_reason"),
             "net_pnl": _float(r.get("total_pnl")), "status": r.get("status")} for pid, r in latest.items()]


def classify(original, other, mode):
    """Why a cycle's decision differs from ORIGINAL (no difference is accepted silently)."""
    notes = " ".join(other["notes"])
    if "RECENT_MINUTE_CANDLE_GAP" in notes:
        return "DATA_QUALITY: 1-minute bar gap at commit (envelope rule, kept in both)"
    if "AI_DEADLINE_LATCH" in notes or ("Required AI review unavailable" in notes and MODES[mode][0] == "strict"):
        return "INFRASTRUCTURE_REGRESSION: session-wide AI latch after a slow (usually diagnostic) call"
    if "alert not sent" in notes:
        return "INFRASTRUCTURE_REGRESSION: 0.5 s SMTP receipt requirement"
    if "Required AI review unavailable" in notes or "AI_DEADLINE_MISSED" in notes:
        return "REQUIRED_SAFETY: this entry's own AI review missed the 20 s deadline"
    if original["decision"] in ("HOLD", "EXIT_ALERT") or other["decision"] in ("HOLD", "EXIT_ALERT"):
        return "CONSEQUENTIAL: position path differs after an earlier refused/extra entry"
    return "UNRESOLVED"


def run(data_dir, work, out_path):
    csv.field_size_limit(10**9)          # decision_inputs cells hold a whole cycle's inputs
    days = sorted(p.name for p in Path(data_dir).iterdir()
                  if p.is_dir() and len(p.name) == 10 and (p / "decision_inputs.csv").exists())
    work = Path(work)
    report = {"model": {"ai_deadline_seconds": AI_DEADLINE, "smtp_seconds": SMTP_SECONDS,
                        "receipt_window_seconds": RECEIPT_WINDOW, "infrastructure": "healthy (no I/O faults)"},
              "days": {}}
    for name in days:
        target = work / "data" / name
        target.mkdir(parents=True, exist_ok=True)
        for file in FILES:
            source = Path(data_dir) / name / file
            if source.exists():
                shutil.copyfile(source, target / file)
        settings = Settings(storage=StorageConfig(data_dir=str(work / "data"), log_dir=str(work / "logs")))
        day = date.fromisoformat(name)
        store = CsvStore(settings, day)
        live = live_decisions(store)
        counterfactual = name == "2026-10-22"
        runs = {mode: replay(settings, day, mode, counterfactual) for mode in MODES}
        base = {c["t"]: c for c in runs["ORIGINAL"]["cycles"] if c["kind"] == "CYCLE"}
        fidelity = Counter()
        for t, cycle in base.items():
            recorded = live.get(t[:19])
            if recorded is None:
                fidelity["no_live_row"] += 1
            elif counterfactual:
                fidelity["counterfactual_not_compared"] += 1
            elif recorded == cycle["decision"]:
                fidelity["match"] += 1
            else:
                fidelity[f"live {recorded} vs replay {cycle['decision']}"] += 1
        diffs = {}
        for mode in [m for m in MODES if m != "ORIGINAL"]:
            rows = []
            for cycle in runs[mode]["cycles"]:
                if cycle["kind"] != "CYCLE" or cycle["t"] not in base:
                    continue
                original = base[cycle["t"]]
                if original["decision"] != cycle["decision"]:
                    rows.append({"t": cycle["t"], "original": original["decision"], mode.lower(): cycle["decision"],
                                 "candidate_signal": original["candidate"], "notes": cycle["notes"],
                                 "class": classify(original, cycle, mode)})
            diffs[mode] = rows
        report["days"][name] = {
            "cycles": len(base), "counterfactual_infra_removed": counterfactual,
            "harness_fidelity_vs_live": dict(fidelity),
            "entries": {mode: sum(c["decision"] in ("BUY_CALL_ALERT", "BUY_PUT_ALERT") for c in runs[mode]["cycles"])
                        for mode in MODES},
            "live_entries": sum(v in ("BUY_CALL_ALERT", "BUY_PUT_ALERT") for v in live.values()),
            "live_trades": live_trades(store),
            "live_net_pnl": round(sum(t["net_pnl"] or 0 for t in live_trades(store)), 2),
            "trades": {mode: runs[mode]["trades"] for mode in MODES},
            "net_pnl": {mode: round(sum(t["net_pnl"] for t in runs[mode]["trades"]), 2) for mode in MODES},
            "ai": {mode: {"latch": runs[mode]["ai_latch"]} for mode in MODES},
            "first_slow_ai_call": runs["DEPLOYED"]["first_slow_ai_call"],
            "deployed_alert_refusals": runs["DEPLOYED"]["alert_refusals"],
            "infra_reasons_stripped_cycles": runs["ORIGINAL"]["infra_stripped"],
            "differences": diffs,
        }
    Path(out_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    report = run(args.data, args.work, args.out)
    for name, day in report["days"].items():
        print(name, "cycles", day["cycles"], "live", day["live_entries"], day["live_net_pnl"], "entries", day["entries"],
              "pnl", day["net_pnl"], "fidelity", day["harness_fidelity_vs_live"])


if __name__ == "__main__":
    main()
