"""Run one synthetic, offline research cycle; never a market test."""

from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4

from research.lab.contracts import BacktestResult, DataAvailability, Hypothesis
from research.lab.orchestrator import BoundedResearchOrchestrator


def sample_hypothesis(experiment_id: str = "DEMO-SYNTH-001") -> Hypothesis:
    return Hypothesis(
        experiment_id=experiment_id, strategy_id="DEMO-S1", strategy_version="0.1.0",
        research_question="Does the toy breakout rule beat its baseline after the declared toy cost?",
        hypothesis="For this fabricated sequence, positive toy momentum has positive mean net points.",
        rationale="Synthetic example only; no market inefficiency is asserted.",
        market_regime="SYNTHETIC_TREND", required_data=("synthetic_fixture_v1",),
        data_availability=DataAvailability.SYNTHETIC,
        entry_rule="Enter after a positive toy return observation.",
        exit_rule="Exit at the next fabricated observation.",
        stop_rule="Stop after a fabricated adverse move of one unit.",
        sizing_assumption="One unit; no capital sizing claim.",
        contract_selection="No option contract; synthetic index-point fixture.",
        transaction_cost_model="Fixed synthetic cost of 0.25 points per round trip.",
        failure_modes=("small sample", "synthetic distribution", "serial dependence not modelled"),
        falsifiable_prediction="Mean net toy return is positive in the predeclared toy fixture.",
        minimum_evidence="At least 80 trades, 30 independent weeks, real costs and positive weekly-block CI.",
        training_period="synthetic train fixture", validation_period="synthetic validation fixture",
        test_period="synthetic locked fixture; not market data", parameters={"toy_cost": 0.25},
    )


class SyntheticDemoAdapter:
    """Small explicit adapter proving execution order; it is not a market simulator."""

    def __init__(self):
        self.calls = []

    def validate_implementation(self, hypothesis):
        self.calls.append("implementation")
        return True

    def run_unit_tests(self, hypothesis):
        self.calls.append("unit_test")
        return hypothesis.data_availability is DataAvailability.SYNTHETIC

    def backtest(self, hypothesis):
        self.calls.append("backtest")
        toy_returns = (0.8, -0.4, 0.3, 0.1, -0.2, 0.5, -0.7, 0.2)
        cost = float(hypothesis.parameters["toy_cost"])
        net = tuple(value - cost for value in toy_returns)
        mean_net = sum(net) / len(net)
        return BacktestResult(
            dataset="synthetic_fixture_v1", data_availability=DataAvailability.SYNTHETIC,
            training_period="synthetic train fixture", validation_period="synthetic validation fixture",
            test_period="synthetic locked fixture; not market data", sample_size=len(net),
            independent_weeks=4,
            metrics={"mean_net": mean_net, "confidence_interval_low": None,
                     "confidence_interval_high": None, "win_rate": sum(x > 0 for x in net) / len(net)},
            baseline_metrics={"mean_net": 0.0},
            cost_sensitivity={"base_cost": cost,
                               "doubled_cost_mean_net": sum(x - cost for x in net) / len(net)},
            complete_path_fraction=1.0, code_version="research-lab-demo-v1",
            input_fingerprint="synthetic-fixture-sha256-demo-only", tests_passed=True,
            limitations=("fabricated returns; no real NIFTY or options data", "8 observations / 4 toy weeks",
                         "no fill, liquidity, IV, or execution model"),
        )

    def stress_test(self, hypothesis, result):
        self.calls.append("stress_test")
        return result.cost_sensitivity.get("doubled_cost_mean_net", 0) > 0


def sample_backtest() -> BacktestResult:
    """Return the toy result for contract tests; this is never market evidence."""
    return SyntheticDemoAdapter().backtest(sample_hypothesis())


def run_demo(output_dir: Path | None = None) -> dict:
    root = Path(output_dir) if output_dir is not None else Path(__file__).resolve().parents[1]
    suffix = uuid4().hex[:10]
    hypothesis = sample_hypothesis(f"DEMO-SYNTH-{suffix}")
    adapter = SyntheticDemoAdapter()
    result = BoundedResearchOrchestrator(
        registry_path=root / "experiments" / "registry.csv", artifact_root=root,
    ).run_and_record(hypothesis, adapter=adapter,
                     timestamp=datetime(2026, 10, 12, tzinfo=timezone.utc))
    result.artifact["adapter_stage_order"] = adapter.calls
    return dict(result.artifact, artifact_path=result.record.artifact_path,
                registry_path=str(root / "experiments" / "registry.csv"))


def main() -> int:
    result = run_demo()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
