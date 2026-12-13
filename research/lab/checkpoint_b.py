"""Execute one bounded read-only S1 reproduction/audit cycle on local history."""

from datetime import datetime
from pathlib import Path
import json
from uuid import uuid4

from app.utils.time_utils import IST
from research.lab.adapters import S1HistoricalAdapter, S1_STRATEGY_VERSION, S1_RULE
from research.lab.contracts import DataAvailability, Hypothesis
from research.lab.orchestrator import BoundedResearchOrchestrator
from research.lab.registry import write_immutable_json

ROOT = Path(__file__).resolve().parents[2]


def s1_hypothesis(experiment_id: str) -> Hypothesis:
    return Hypothesis(
        experiment_id=experiment_id,
        strategy_id="S1",
        strategy_version=S1_STRATEGY_VERSION,
        research_question="Reproduce and adversarially audit the registered S1 opening-range breakout IS result using bounded local history.",
        hypothesis="The exact preregistered S1 rule has positive net index-point expectancy after its registered costs.",
        rationale="Existing registered hypothesis under audit. It is reproduced unchanged to verify its recorded rejection; no new strategy claim or independent confirmation is made.",
        market_regime="All represented regular-session regimes; descriptive breakdowns only",
        required_data=("nifty_vix_5m_provider_historical",),
        data_availability=DataAvailability.PROVIDER_HISTORICAL,
        entry_rule=S1_RULE,
        exit_rule="Existing research.screen.simulate: next bar onward, stop-first, 15:10 hard exit",
        stop_rule="Registered S1 range stop capped at 0.5 x expected daily move",
        sizing_assumption="Index signal only; no position sizing or executable option risk inferred",
        contract_selection="No contract for primary signal evaluation; secondary repricing uses existing option_sim nearest-expiry rule",
        transaction_cost_model="Existing screen: 4 index points + 5 points/hour; secondary option marks use option_sim modeled spread/current configured fees",
        failure_modes=("historical period previously exposed", "missing intraday bars/path incompleteness",
                       "index points are not option P&L", "no historical option bid/ask", "parameter and strategy selection bias"),
        falsifiable_prediction="The existing S1 sample mean net points and weekly-block lower 95% bound are both positive.",
        minimum_evidence="Registered S1 gates plus 80 trades, 30 ISO entry weeks, >=95% complete paths, doubled-friction stress and independent/OOS review",
        training_period="2022-01-03..2024-12-31 registered screen IS (previously exposed)",
        validation_period="Not run; all later historical outcomes remain excluded from the primary signal evaluation",
        test_period="Declared forward holdout 2026-10-12 onward; NOT EXECUTED or accessed in this checkpoint",
        parameters={"opening_range": "09:15-09:40", "stop_cap_expected_move": 0.5,
                    "target_multiple": 2.0, "diagnostic_neighbors": [[0.45, 1.8], [0.45, 2.2], [0.55, 1.8], [0.55, 2.2]]},
        post_hoc=False,
    )


def run_checkpoint_b() -> dict:
    experiment_id = f"CHECKPOINT-B-S1-{datetime.now(IST):%Y%m%dT%H%M%S}-{uuid4().hex[:8]}"
    adapter = S1HistoricalAdapter()
    registry = ROOT / "research" / "experiments" / "registry.csv"
    orchestrator = BoundedResearchOrchestrator(registry_path=registry, artifact_root=ROOT / "research")
    cycle = orchestrator.run_and_record(
        s1_hypothesis(experiment_id), adapter=adapter,
        timestamp=datetime.now(IST),
    )
    evidence = adapter.report_sections()
    evidence_dir = ROOT / "research" / "reports" / f"{experiment_id}-evidence"
    paths = {}
    for name, key in (("data_quality.json", "data_quality"),
                      ("provenance.json", "evidence_files"),
                      ("adversarial_review.json", "adversarial_review"),
                      ("evaluation.json", "trades"),
                      ("option_repricing.json", "option_repricing"),
                      ("stress_sensitivity.json", "stress")):
        document = evidence.get(key)
        if key == "evaluation":
            document = {"strategy_id": "S1", "strategy_version": S1_STRATEGY_VERSION,
                        "primary_result": cycle.record.to_csv_row(),
                        "trades": document, "signal_universe": evidence.get("signal_universe"),
                        "same_signal_baseline": evidence.get("same_signal_baseline")}
        if key == "provenance":
            document = {"classification": "PROVIDER_HISTORICAL", "references": document,
                        "option_execution_quotes": "UNAVAILABLE",
                        "final_holdout_accessed": False,
                        "collection_timestamp": None,
                        "note": "Exchange timestamps are in CSV; collection timestamps are not recorded in those CSV files."}
        paths[name] = str(write_immutable_json(evidence_dir, name, document or {}))
    return {
        "experiment_id": experiment_id,
        "decision": cycle.record.decision.value,
        "reason": cycle.record.reason,
        "state_history": list(cycle.record.state_history),
        "primary_metrics": cycle.backtest.metrics,
        "cost_sensitivity": cycle.backtest.cost_sensitivity,
        "option_pricing_status": evidence["option_repricing"]["status"],
        "option_profitability_claim_status": evidence["option_repricing"]["profitable_claim_status"],
        "oos_attempted": False,
        "registered_s1_is_pass": evidence["registered_screen_round1_s1_assessment"],
        "evidence_dir": str(evidence_dir),
        "files": paths,
        "unit_tests": evidence["stress"]["unit_test_report"],
    }

if __name__ == "__main__":
    print(json.dumps(run_checkpoint_b(), indent=2, sort_keys=True, default=str))
