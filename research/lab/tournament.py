"""Bounded, index-signal-only tournament over existing deterministic rules.

The two implemented families reuse screen_round4.s11/s12 and its walk routine.
All results use previously exposed history through 2024-12-31 and are exploratory.
This module never reads the reserved forward period, prices options, or writes to
the external history tree.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import importlib.metadata
import json
import math
import platform
import sys
from pathlib import Path

from research.download_history import HISTORY_DIR
from research.evaluate import block_bootstrap
from research.lab.adapters import S1_IS_END, _bounded_screen_days, _sha256
from research.lab.contracts import BacktestResult, DataAvailability, Hypothesis
from research.lab.orchestrator import BoundedResearchOrchestrator, ResearchExecutionAdapter
from research.lab.registry import write_immutable_json
from research.screen import DECAY_POINTS_PER_HOUR, FRICTION_POINTS

ROOT = Path(__file__).resolve().parents[2]
START_DATE = "2022-01-03"
END_DATE = "2024-12-31"
REGISTRY = ROOT / "research" / "experiments" / "registry_checkpoint_c.csv"
FAMILIES = {
    "TC-A-RETEST": {
        "name": "Opening-range breakout and retest",
        "version": "S12-screen-round4-2026-10-09",
        "rule": "research.screen_round4.s12",
        "rationale": "A break that holds outside the first 30-minute range and retests its boundary may indicate acceptance and continuation.",
        "regime": "Directional continuation after a confirmed opening-range breakout; regime label is UNKNOWN until observable at the signal timestamp.",
        "entry": "Require the six 09:15-09:40 bars. Between 09:45 and 11:25, first close at least 0.25 current Wilder ATR beyond range. Within the next three scheduled 5-minute bars, enter on a boundary retest whose close remains outside; cancel on a close back inside or breach more than 0.5 frozen ATR through the boundary.",
        "exit": "Use existing screen_round4.walk: check from the next bar, stop before target, target 2R, otherwise close of the twelfth scheduled bar.",
        "stop": "Retest-bar extreme plus/minus 0.25 frozen ATR; existing evaluator rejects non-positive risk.",
        "prediction": "The fixed-rule mean net index points is positive and the weekly-block 95% lower bound for net points is positive after registered index friction and time decay.",
        "invalid": "Non-positive mean, confidence interval not wholly above zero, inadequate weeks/sample/path coverage, or negative doubled-fixed-friction expectancy.",
        "weakness": "Only one trade/day; retest rule is sensitive to missing scheduled bars and candle-path ambiguity; target assumes index OHLC fills.",
        "red_team": "A breakout and retest can be a late entry into a failed move; OHLC cannot order retest and adverse excursions within a candle, and short holding windows may understate slippage.",
        "option_review": "No executable option bid/ask is available. Directional index points cannot be mapped to option P&L; theta, IV, strike liquidity, spread and contract fills remain unverified.",
        "risk_review": "One position per day; deterministic stop; no lot sizing or portfolio VaR inference. Report point-risk distribution and incomplete paths; no production risk controls are imported or modified.",
    },
    "TC-C-REVERSAL": {
        "name": "Failed-breakout reversal",
        "version": "S11-screen-round4-2026-10-09",
        "rule": "research.screen_round4.s11",
        "rationale": "A range-edge excursion that closes back inside can indicate rejection and a move toward the range midpoint.",
        "regime": "Opening-range rejection / failed breakout; classify only from the candle and prior bars available at the entry close.",
        "entry": "Require the six 09:15-09:40 bars. Between 09:45 and 11:25, first candle reaching at least 0.25 current Wilder ATR beyond a range edge and closing strictly inside; reverse the excursion direction at that close. Require midpoint reward/risk of at least 1.5.",
        "exit": "Use existing screen_round4.walk: check from the next bar, stop before target, target at opening-range midpoint, otherwise close of the tenth scheduled bar.",
        "stop": "Rejection-bar extreme plus/minus 0.25 current ATR; invalid risk is rejected.",
        "prediction": "The fixed-rule mean net index points is positive and the weekly-block 95% lower bound for net points is positive after registered index friction and time decay.",
        "invalid": "Non-positive mean, confidence interval not wholly above zero, inadequate weeks/sample/path coverage, or negative doubled-fixed-friction expectancy.",
        "weakness": "Strong trend days may repeatedly invalidate countertrend entries; midpoint target limits reward and candle-only excursion tests obscure intrabar order.",
        "red_team": "A close back inside may be a pause rather than rejection; trend persistence, one-bar noise, and adverse fill/slippage can erase the nominal midpoint reward.",
        "option_review": "No executable option bid/ask is available. Directional index points cannot be mapped to option P&L; theta, IV, strike liquidity, spread and contract fills remain unverified.",
        "risk_review": "One position per day; deterministic stop; no lot sizing or portfolio VaR inference. Report point-risk distribution and incomplete paths; no production risk controls are imported or modified.",
    },
}

UNIMPLEMENTED_FAMILIES = {
    "TC-B-PULLBACK": "UNVERIFIED: no frozen deterministic family adapter selected for this tournament.",
    "TC-D-MEANREVERT": "UNVERIFIED: no preregistered timestamp-safe regime-filtered mean-reversion evaluator selected.",
}


def _digest_document(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _hypothesis(experiment_id: str, family_id: str, spec: dict) -> Hypothesis:
    return Hypothesis(
        experiment_id=experiment_id,
        strategy_id=family_id,
        strategy_version=spec["version"],
        research_question=f"Does the fixed {spec['name']} rule show positive net underlying signal expectancy on the exposed historical screen window?",
        hypothesis=spec["prediction"],
        rationale=spec["rationale"],
        market_regime=spec["regime"],
        required_data=("nifty_vix_5m_provider_historical",),
        data_availability=DataAvailability.PROVIDER_HISTORICAL,
        entry_rule=spec["entry"],
        exit_rule=spec["exit"],
        stop_rule=spec["stop"],
        sizing_assumption="One index signal per session; index points only, no contract sizing or option P&L mapping.",
        contract_selection="Not applicable to underlying signal performance; option execution is not evaluated.",
        transaction_cost_model=f"Existing index proxy: {FRICTION_POINTS:g} points fixed plus {DECAY_POINTS_PER_HOUR:g} points/hour; doubled fixed friction is descriptive sensitivity.",
        failure_modes=(spec["weakness"], "historical window previously exposed", "missing OHLC intrabar order", "option execution unavailable", "multiple family selection"),
        falsifiable_prediction=spec["prediction"],
        minimum_evidence="At least 80 complete trades and 30 ISO entry weeks; complete-path fraction >=95%; positive mean net points with weekly-block 95% lower bound >0; baseline and doubled-fixed-friction results reported. These floors do not make exposed data independent.",
        training_period=f"{START_DATE}..{END_DATE}, previously exposed index history; exploratory only",
        validation_period="NOT RUN; all local historical screen data are treated as exposed",
        test_period="NOT EXECUTED; reserved forward paper period from 2026-10-12 onward is inaccessible to this tournament",
        parameters={"entry_window": "09:45..11:25", "costs": "4 points + 5 points/hour", "revision": 1,
                    "revision_rationale": "Initial frozen rule reproduction; no result-driven changes.",
                    "complexity_change": "none; existing deterministic rule reused", "falsifier": spec["invalid"]},
        post_hoc=True,
    )


def _environment_manifest(specs: dict[str, dict]) -> dict:
    data_files = sorted((HISTORY_DIR / "index").glob("*_5m_*.csv"))
    eligible = [path for path in data_files if path.stem.rsplit("_", 1)[-1] <= END_DATE[:7]]
    sources = [ROOT / "research" / "lab" / "tournament.py",
               ROOT / "research" / "lab" / "adapters.py",
               ROOT / "research" / "lab" / "contracts.py",
               ROOT / "research" / "lab" / "orchestrator.py",
               ROOT / "research" / "screen.py",
               ROOT / "research" / "screen_round4.py",
               ROOT / "research" / "evaluate.py",
               ROOT / "research" / "download_history.py"]
    requirement_files = [ROOT / "requirements.txt", ROOT / "requirements-ai.txt"]
    distributions = sorted(f"{item.metadata['Name']}=={item.version}" for item in importlib.metadata.distributions()
                           if item.metadata.get("Name"))
    data_hashes = {str(path): _sha256(path) for path in eligible}
    code_hashes = {str(path.relative_to(ROOT)).replace("\\", "/"): _sha256(path) for path in sources}
    requirement_hashes = {str(path.relative_to(ROOT)).replace("\\", "/"): _sha256(path)
                          for path in requirement_files if path.exists()}
    return {
        "schema_version": 1,
        "classification": "EXPLORATORY_REPRODUCTION_ON_PREVIOUSLY_EXPOSED_HISTORY",
        "data_window": [START_DATE, END_DATE],
        "reserved_forward_accessed": False,
        "data_files": data_hashes,
        "source_sha256": code_hashes,
        "requirements_sha256": requirement_hashes,
        "python": sys.version,
        "platform": platform.platform(),
        "installed_distributions": distributions,
        "hypotheses_sha256": _digest_document(specs),
        "git_revision": None,
        "git_note": "No repository metadata is assumed; source and data hashes identify this run.",
    }


def _summarise(rows: list[dict], label: str) -> dict:
    complete = [row for row in rows if not row.get("incomplete") and not row.get("unresolved")]
    nets = [float(row["net"]) for row in complete]
    rs = [float(row["R"]) for row in complete]
    if not complete:
        return {"label": label, "trades": len(rows), "complete_trades": 0, "weeks": 0,
                "mean_net_points": None, "net_ci95": None, "mean_R": None, "R_ci95": None,
                "profit_factor": None, "max_drawdown_points": None}
    mean_net, net_low, net_high, weeks, _, status = block_bootstrap(complete, value="net", day="day")
    mean_r, r_low, r_high, _, _, r_status = block_bootstrap(complete, value="R", day="day")
    wins, losses = sum(value for value in nets if value > 0), -sum(value for value in nets if value < 0)
    daily: dict[str, float] = defaultdict(float)
    for row in sorted(complete, key=lambda item: (item["day"], item["time"])):
        daily[row["day"]] += float(row["net"])
    running = peak = 0.0
    drawdown = 0.0
    for day in sorted(daily):
        running += daily[day]
        peak = max(peak, running)
        drawdown = min(drawdown, running - peak)
    exits = defaultdict(int)
    for row in complete:
        exits[row.get("how", "UNKNOWN")] += 1
    return {
        "label": label, "trades": len(rows), "complete_trades": len(complete),
        "incomplete_trades": len(rows) - len(complete), "complete_path_fraction": len(complete) / len(rows),
        "weeks": weeks, "bootstrap_status": status, "mean_net_points": mean_net,
        "net_ci95": [net_low, net_high] if status == "OK" else None,
        "mean_R": mean_r, "R_ci95": [r_low, r_high] if r_status == "OK" else None,
        "total_net_points": sum(nets), "profit_factor": wins / losses if losses else None,
        "win_rate": sum(value > 0 for value in nets) / len(nets),
        "max_drawdown_points": drawdown,
        "mean_risk_points": sum(float(row.get("risk", 0)) for row in complete) / len(complete),
        "max_risk_points": max(float(row.get("risk", 0)) for row in complete),
        "exit_counts": dict(exits),
    }


def _regime_slices(rows: list[dict]) -> dict:
    groups: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        for dimension, value in row.get("regimes", {}).items():
            groups[dimension][value].append(row)
    result = {}
    for dimension, buckets in groups.items():
        result[dimension] = {bucket: _summarise(values, bucket) for bucket, values in sorted(buckets.items())}
    return result


def _classify_trade(day, trade: dict) -> dict:
    entry_i = day.index_of(trade["time"])
    close = day.bars[entry_i][4]
    atr = day.atr[entry_i]
    displacement = close - day.bars[0][1]
    gap = day.bars[0][1] / day.prev_close - 1 if day.prev_close else None
    clock = trade["time"]
    return {
        "direction": trade["direction"],
        "trend_or_range_at_entry": "UNKNOWN" if not atr else ("TRENDING" if abs(displacement) >= 0.5 * atr else "RANGING"),
        "prior_volatility_proxy": "UNKNOWN" if day.cheap is None else ("HIGH_RELATIVE" if day.cheap else "LOW_RELATIVE"),
        "gap": "UNKNOWN" if gap is None else ("GAP_UP" if gap > 0 else "GAP_DOWN" if gap < 0 else "FLAT"),
        "entry_period": "OPENING" if clock < "10:15" else "MIDDAY" if clock < "13:30" else "CLOSING",
        "expiry_session": "UNKNOWN",
        "bullish_bearish_session": "UNKNOWN",
    }


class TournamentAdapter(ResearchExecutionAdapter):
    def __init__(self, family_id: str, experiment_id: str, spec: dict, manifest: dict):
        self.family_id, self.experiment_id, self.spec, self.manifest = family_id, experiment_id, spec, manifest
        self.trades: list[dict] = []
        self.evidence: dict = {}
        self.test_passed = False

    def validate_implementation(self, hypothesis: Hypothesis) -> bool:
        from research import screen_round4
        function_name = self.spec["rule"].rsplit(".", 1)[-1]
        expected = getattr(screen_round4, function_name, None)
        return (hypothesis.strategy_id == self.family_id
            and expected is (screen_round4.s12 if self.family_id == "TC-A-RETEST" else screen_round4.s11))

    def run_unit_tests(self, hypothesis: Hypothesis) -> bool:
        import subprocess
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests/test_research_tournament.py", "tests/test_frozen_s3.py"],
            cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
        self.test_passed = completed.returncode == 0
        self.evidence["unit_test"] = {"status": "PASSED" if self.test_passed else "FAILED",
                                       "returncode": completed.returncode,
                                       "output_tail": completed.stdout[-3000:],
                                       "error_tail": completed.stderr[-1500:]}
        return self.test_passed

    def backtest(self, hypothesis: Hypothesis) -> BacktestResult:
        from research import screen, screen_round4

        rule = screen_round4.s12 if self.family_id == "TC-A-RETEST" else screen_round4.s11
        rows, skipped, cost_rows = [], defaultdict(int), []
        comparison = {"S1_REGISTERED": [], "SIMPLE_DIRECTIONAL": []}
        session_count = 0
        qualities = None
        with _bounded_screen_days(END_DATE) as (_, all_days, qualities):
            days = [day for day in all_days if START_DATE <= day.date <= END_DATE]
            session_count = len(days)
            for day in days:
                result = rule(day)
                if isinstance(result, str):
                    skipped[result] += 1
                elif result is None or result.get("unresolved"):
                    skipped["unresolved_or_invalid_path"] += 1
                else:
                    result = dict(result)
                    result["regimes"] = _classify_trade(day, result)
                    rows.append(result)
                    doubled = rule(day, screen.FRICTION_POINTS * 2)
                    if isinstance(doubled, dict) and not doubled.get("unresolved"):
                        cost_rows.append(doubled)
                base = screen.s1(day)
                if base:
                    comparison["S1_REGISTERED"].append(base)
                entry_i = day.index_of("09:45")
                if entry_i is not None:
                    close, opening, atr = day.bars[entry_i][4], day.bars[0][1], day.atr[entry_i]
                    direction = 1 if close > opening else -1 if close < opening else 0
                    if direction and atr and atr > 0:
                        simple = screen.simulate(day, entry_i, direction, close,
                                                 close - direction * atr, exit_clock="15:10")
                        if simple:
                            simple["regimes"] = _classify_trade(day, simple)
                            comparison["SIMPLE_DIRECTIONAL"].append(simple)

        complete = [row for row in rows if not row.get("incomplete") and not row.get("unresolved")]
        summary = _summarise(rows, self.spec["name"])
        baseline = {name: _summarise(values, name) for name, values in comparison.items()}
        baseline["NO_TRADE"] = {"label": "NO_TRADE", "trades": 0, "mean_net_points": 0.0,
                                "profit_factor": None, "max_drawdown_points": 0.0, "net_ci95": None}
        stress = _summarise(cost_rows, "doubled_fixed_friction")
        regimes = _regime_slices(complete)
        all_quality = qualities or {}
        nifty_quality = all_quality.get("NIFTY", {})
        session_quality = nifty_quality.get("sessions", {})
        expected_slots = 75
        complete_sessions = sum(info.get("bars") == expected_slots for info in session_quality.values())
        self.trades = rows
        self.evidence = {
            "outcome_type": "UNDERLYING_SIGNAL_PERFORMANCE",
            "option_execution_simulation": "NOT_RUN",
            "verified_option_paper_performance": "UNVERIFIED",
            "index_points_to_option_profit_conversion": "PROHIBITED",
            "family": self.family_id, "strategy_version": self.spec["version"],
            "status": "COMPLETE", "classification": "EXPLORATORY_PREVIOUSLY_EXPOSED_DATA",
            "session_count": session_count, "quality": {
                "days_with_all_75_slots": complete_sessions,
                "days_with_missing_slots": len(session_quality) - complete_sessions,
                "invalid_rows": nifty_quality.get("invalid_rows"),
                "duplicate_timestamps": nifty_quality.get("duplicate_timestamps"),
                "files_used": nifty_quality.get("files", []),
            },
            "skip_reasons": dict(skipped), "strategy": summary,
            "comparison_baselines": baseline, "cost_sensitivity": stress,
            "regime_slices": regimes, "trade_records": rows,
            "regime_limitations": {
                "trend_range": "At-entry open-to-close displacement / current ATR threshold; decision-time valid, but coarse.",
                "volatility": "Existing prior-session six-day realized-versus-prior-VIX proxy; UNKNOWN when unavailable.",
                "gap": "Open versus previous close; known at session open.",
                "entry_period": "Entry timestamp bucket.",
                "expiry_session": "UNKNOWN; expiry calendar intentionally not loaded into this index-signal tournament.",
                "bullish_bearish_session": "UNKNOWN; no full-session outcome used to classify an intraday decision.",
            },
            "reviews": {
                "researcher": self.spec["rationale"], "red_team": self.spec["red_team"],
                "implementer": f"Reused {self.spec['rule']} and existing round-4 walk; no parallel exit engine.",
                "options_microstructure_reviewer": self.spec["option_review"],
                "portfolio_risk_reviewer": self.spec["risk_review"],
                "statistical_auditor": "The deterministic auditor gates sample, weeks, CI, path coverage, baseline, costs, OOS, independent review and multiplicity; all historical data are exposed.",
                "research_director": "Pending deterministic evidence gates; no agent voting.",
            },
            "environment_manifest": self.manifest,
        }
        net_ci = summary.get("net_ci95") or [None, None]
        r_ci = summary.get("R_ci95") or [None, None]
        fingerprint = _digest_document({"manifest": self.manifest, "family": self.family_id,
                                         "version": self.spec["version"], "hypothesis": hypothesis.to_dict()})
        mean = summary.get("mean_net_points")
        metrics = {"mean_net": mean, "confidence_interval_low": net_ci[0],
                   "confidence_interval_high": net_ci[1], "mean_R": summary.get("mean_R"),
                   "R_ci_low": r_ci[0], "R_ci_high": r_ci[1], "profit_factor": summary.get("profit_factor"),
                   "max_drawdown_points": summary.get("max_drawdown_points"),
                   "complete_trade_count": summary.get("complete_trades", 0)}
        cost_sensitivity = {"doubled_fixed_friction_mean_net": stress.get("mean_net_points"),
                            "fixed_cost_only": FRICTION_POINTS * 2,
                            "time_decay_points_per_hour_unchanged": DECAY_POINTS_PER_HOUR}
        limits = ("Previously exposed historical data; exploratory only.",
                  "No OOS, validation, or reserved forward period accessed.",
                  "Underlying signal performance only; no option execution simulation.",
                  "Historical option bid/ask unavailable; verified option paper performance UNVERIFIED.",
                  "Expiry-session and full-session bullish/bearish classifications UNKNOWN.",
                  "OHLC bars do not identify intrabar event ordering or executable fills.")
        complete_fraction = summary.get("complete_path_fraction")
        self.evidence["statistical_summary"] = {"metrics": metrics, "cost_sensitivity": cost_sensitivity,
                                                "minimums_met": bool(summary.get("complete_trades", 0) >= 80
                                                                     and summary.get("weeks", 0) >= 30
                                                                     and (complete_fraction or 0) >= 0.95),
                                                "gates_passed": False}
        return BacktestResult(
            dataset="nifty_vix_5m_provider_historical", data_availability=DataAvailability.PROVIDER_HISTORICAL,
            training_period=f"{START_DATE}..{END_DATE} (exposed; exploratory)",
            validation_period="NOT RUN; all local history exposed",
            test_period="NOT EXECUTED; reserved forward period inaccessible",
            sample_size=int(summary.get("complete_trades", 0)), independent_weeks=int(summary.get("weeks", 0)),
            metrics=metrics, cost_sensitivity=cost_sensitivity,
            complete_path_fraction=complete_fraction, code_version=fingerprint,
            input_fingerprint=fingerprint, tests_passed=self.test_passed,
            limitations=limits, baseline_metrics={"s1_mean_net": baseline["S1_REGISTERED"].get("mean_net_points"),
                                                  "simple_directional_mean_net": baseline["SIMPLE_DIRECTIONAL"].get("mean_net_points"),
                                                  "no_trade_mean_net": 0.0},
            oos_gate_passed=False, final_holdout_locked=False, final_holdout_access_count=0,
            independent_review_passed=False, multiple_testing_reviewed=False)

    def stress_test(self, hypothesis: Hypothesis, result: BacktestResult) -> bool:
        stress_mean = result.cost_sensitivity.get("doubled_fixed_friction_mean_net")
        return stress_mean is not None and math.isfinite(float(stress_mean))

    def report_sections(self) -> dict:
        return self.evidence


def run_tournament() -> dict:
    from uuid import uuid4

    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    tournament_id = f"CHECKPOINT-C-{stamp}-{uuid4().hex[:8]}"
    specs = {family: {key: value for key, value in spec.items()} for family, spec in FAMILIES.items()}
    hypothesis_docs = {}
    for family, spec in specs.items():
        experiment_id = f"{tournament_id}-{family.removeprefix('TC-')}"
        hypothesis_docs[family] = _hypothesis(experiment_id, family, spec).to_dict()
    hypotheses_hash = _digest_document(hypothesis_docs)
    for family, document in hypothesis_docs.items():
        write_immutable_json(ROOT / "research" / "tournament" / "hypotheses",
                             f"{tournament_id}-{family}.json", document)
    manifest = _environment_manifest(specs)
    manifest["hypotheses_sha256"] = hypotheses_hash
    manifest_path = write_immutable_json(ROOT / "research" / "tournament" / "manifests",
                                         f"{tournament_id}.json", manifest)
    orchestrator = BoundedResearchOrchestrator(registry_path=REGISTRY, artifact_root=ROOT / "research")
    outputs = []
    status_path = ROOT / "research" / "tournament_status.json"
    status_path.write_text(json.dumps({"tournament_id": tournament_id, "status": "RUNNING",
                                      "families": list(specs), "completed": 0}, indent=2), encoding="utf-8")
    try:
        for family, spec in specs.items():
            status_path.write_text(json.dumps({"tournament_id": tournament_id, "status": "RUNNING",
                                              "current_family": family, "completed": len(outputs)}, indent=2),
                                   encoding="utf-8")
            experiment_id = hypothesis_docs[family]["experiment_id"]
            hypothesis = _hypothesis(experiment_id, family, spec)
            adapter = TournamentAdapter(family, experiment_id, spec, manifest)
            cycle = orchestrator.run_and_record(hypothesis, adapter=adapter,
                                                timestamp=datetime.now().astimezone())
            evidence_dir = ROOT / "research" / "reports" / f"{experiment_id}-evidence"
            evidence_dir.mkdir(parents=True, exist_ok=True)
            evidence_path = write_immutable_json(evidence_dir, "tournament_evidence.json", adapter.report_sections())
            outputs.append({"experiment_id": experiment_id, "strategy_id": family,
                            "decision": cycle.record.decision.value, "reason": cycle.record.reason,
                            "metrics": cycle.backtest.metrics, "evidence": str(evidence_path),
                            "artifact": cycle.record.artifact_path})
    except Exception as error:
        status_path.write_text(json.dumps({"tournament_id": tournament_id, "status": "FAILED",
                                          "completed": len(outputs), "failed_family": family,
                                          "error_type": type(error).__name__}, indent=2), encoding="utf-8")
        raise
    tournament = {
        "schema_version": 1, "tournament_id": tournament_id, "status": "COMPLETE",
        "classification": "EXPLORATORY_REPRODUCTION_ON_PREVIOUSLY_EXPOSED_HISTORY",
        "outcome_type": "UNDERLYING_SIGNAL_PERFORMANCE",
        "option_execution_simulation": "NOT_RUN", "verified_option_paper_performance": "UNVERIFIED",
        "reserved_forward_accessed": False, "revisions_used_per_family": 1,
        "revision_limit_per_family": 3, "agent_independence": "Logical Copilot roles only; profile count is not evidence of independent LLMs.",
        "experiments": outputs, "unimplemented_families": UNIMPLEMENTED_FAMILIES,
        "manifest": str(manifest_path),
    }
    write_immutable_json(ROOT / "research" / "tournament" / "runs", f"{tournament_id}.json", tournament)
    status_path.write_text(json.dumps(tournament, indent=2, sort_keys=True), encoding="utf-8")
    return tournament


if __name__ == "__main__":
    print(json.dumps(run_tournament(), indent=2, sort_keys=True))