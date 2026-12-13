"""Bounded deterministic research pipeline; no broker, scheduler or promotion side effects."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from research.lab.contracts import (
    BacktestResult,
    CriticReview,
    CycleResult,
    Decision,
    ExperimentRecord,
    Hypothesis,
    ResearchState,
    StatisticalReview,
)
from research.lab.registry import append_record, read_records, write_immutable_json

MAX_EXPERIMENTS_PER_FAMILY = 3
MIN_TRADES = 80
MIN_WEEKS = 30
MIN_PATH_COVERAGE = 0.95


class ResearchBudgetExceeded(RuntimeError):
    pass


class StateTransitionError(RuntimeError):
    pass


class ResearchExecutionAdapter(Protocol):
    """Offline adapter boundary; implementations must not access orders/live feeds."""

    def validate_implementation(self, hypothesis: Hypothesis) -> bool: ...

    def run_unit_tests(self, hypothesis: Hypothesis) -> bool: ...

    def backtest(self, hypothesis: Hypothesis) -> BacktestResult: ...

    def stress_test(self, hypothesis: Hypothesis, result: BacktestResult) -> bool: ...


class ResearchDirector:
    """Budgets one experiment from a family per call and caps recorded attempts."""

    def __init__(self, max_per_family: int = MAX_EXPERIMENTS_PER_FAMILY):
        if not 1 <= max_per_family <= MAX_EXPERIMENTS_PER_FAMILY:
            raise ValueError("max_per_family must be between 1 and the hard cap of 3")
        self.max_per_family = max_per_family

    def authorize(self, hypothesis: Hypothesis, prior_attempts: int) -> None:
        if prior_attempts >= self.max_per_family:
            raise ResearchBudgetExceeded(
                f"family {hypothesis.strategy_id} exhausted {self.max_per_family} attempts")


class RedTeamCritic:
    """Deterministic preflight checks; model prose is not a pass condition."""

    def review(self, hypothesis: Hypothesis) -> CriticReview:
        objections = []
        if not hypothesis.data_availability.supports_market_evidence:
            objections.append(f"dataset availability is {hypothesis.data_availability.value}, not verified real data")
        if hypothesis.post_hoc:
            objections.append("hypothesis is post-hoc; treat every result as exploratory")
        if not hypothesis.validation_period or not hypothesis.test_period:
            objections.append("validation and locked-test periods must be specified")
        if not hypothesis.transaction_cost_model.strip():
            objections.append("transaction costs are not specified")
        if not hypothesis.falsifiable_prediction.strip():
            objections.append("prediction is not falsifiable")
        if not hypothesis.minimum_evidence.strip():
            objections.append("minimum evidence is not registered")
        return CriticReview(
            objections=tuple(objections), critical=any("not AVAILABLE" in x for x in objections),
            baseline_required=True, data_leakage_reviewed=False,
            rationale="Deterministic preflight only; literature and independent human/model review remain separate.",
        )


class StatisticalAuditor:
    """Fail-closed acceptance checks for costs, samples, paths and real-data evidence."""

    def review(self, result: BacktestResult, critic: CriticReview) -> StatisticalReview:
        findings = list(critic.objections)
        mean = result.metrics.get("mean_net")
        low = result.metrics.get("confidence_interval_low")
        high = result.metrics.get("confidence_interval_high")
        if not result.data_availability.supports_market_evidence:
            findings.append("dataset is not verified real research data; no profitability conclusion allowed")
        if result.sample_size < MIN_TRADES:
            findings.append(f"sample size {result.sample_size} is below {MIN_TRADES}")
        if result.independent_weeks < MIN_WEEKS:
            findings.append(f"independent weeks {result.independent_weeks} is below {MIN_WEEKS}")
        if mean is None or low is None or high is None:
            findings.append("net expectancy or pre-registered uncertainty interval is missing")
        elif float(mean) <= 0 or float(low) <= 0:
            findings.append("net expectancy or 95% lower confidence bound is not positive")
        if not result.tests_passed:
            findings.append("unit/parity tests did not pass")
        if result.complete_path_fraction is None or result.complete_path_fraction < MIN_PATH_COVERAGE:
            findings.append(f"complete path coverage is below {MIN_PATH_COVERAGE:.0%} or unknown")
        if not result.input_fingerprint:
            findings.append("immutable input/code fingerprint is missing")
        if not result.cost_sensitivity:
            findings.append("cost sensitivity result is missing")
        if not result.baseline_metrics:
            findings.append("registered baseline comparison is missing")
        if not result.oos_gate_passed:
            findings.append("fingerprint-bound independent OOS gate has not passed")
        if not result.final_holdout_locked:
            findings.append("final forward holdout is not declared locked")
        if result.final_holdout_access_count > 1:
            findings.append("locked final holdout was accessed repeatedly")
        if not result.independent_review_passed:
            findings.append("independent review has not passed")
        if not result.multiple_testing_reviewed:
            findings.append("multiple-testing/strategy-selection review is missing")
        accepted = not findings
        return StatisticalReview(
            accepted=accepted, findings=tuple(findings),
            mean_net=float(mean) if mean is not None else None,
            confidence_interval_low=float(low) if low is not None else None,
            confidence_interval_high=float(high) if high is not None else None,
            sample_size=result.sample_size, independent_weeks=result.independent_weeks,
            status="PASS" if accepted else "REJECTED_OR_INCONCLUSIVE",
        )


class BoundedResearchOrchestrator:
    """Run a supplied deterministic backtest through the fixed stage machine."""

    _sequence = tuple(ResearchState)

    def __init__(self, director=None, critic=None, auditor=None,
                 registry_path: Path | None = None, artifact_root: Path | None = None):
        self.director = director or ResearchDirector()
        self.critic = critic or RedTeamCritic()
        self.auditor = auditor or StatisticalAuditor()
        self.registry_path = Path(registry_path) if registry_path else None
        self.artifact_root = Path(artifact_root) if artifact_root else None

    def run_and_record(self, hypothesis: Hypothesis, backtest: BacktestResult | None = None,
                       *, stress_passed: bool = False, implementation_passed: bool = True,
                       adapter: ResearchExecutionAdapter | None = None,
                       timestamp: datetime | None = None) -> CycleResult:
        """Enforce family limits from the persistent registry and record immutable evidence."""
        if self.registry_path is None or self.artifact_root is None:
            raise ValueError("run_and_record requires registry_path and artifact_root")
        history = read_records(self.registry_path)
        if any(row["experiment_id"] == hypothesis.experiment_id for row in history):
            raise ValueError(f"experiment_id already recorded: {hypothesis.experiment_id}")
        prior_attempts = sum(row["strategy_id"] == hypothesis.strategy_id for row in history)
        result = self.run(hypothesis, backtest, prior_attempts=prior_attempts,
                          stress_passed=stress_passed, implementation_passed=implementation_passed,
                          adapter=adapter,
                          timestamp=timestamp)
        safe_id = hypothesis.experiment_id
        hypothesis_path = write_immutable_json(
            self.artifact_root / "hypotheses", f"{safe_id}.json", hypothesis.to_dict())
        version_path = write_immutable_json(
            self.artifact_root / "strategy_versions" / hypothesis.strategy_id,
            f"{hypothesis.strategy_version}.json", hypothesis.to_dict())
        artifact_path = write_immutable_json(
            self.artifact_root / "reports", f"{safe_id}.json", result.artifact)
        if result.record.decision is Decision.REJECT:
            write_immutable_json(self.artifact_root / "rejected", f"{safe_id}.json", result.artifact)
        record = replace(result.record, artifact_path=str(artifact_path))
        append_record(self.registry_path, record)
        result.artifact.update({"artifact_path": str(artifact_path),
                                "hypothesis_path": str(hypothesis_path),
                                "strategy_version_path": str(version_path)})
        return replace(result, record=record)

    def run(self, hypothesis: Hypothesis, backtest: BacktestResult | None = None,
            *, prior_attempts: int = 0, stress_passed: bool = False,
            implementation_passed: bool = True,
            adapter: ResearchExecutionAdapter | None = None,
            timestamp: datetime | None = None) -> CycleResult:
        self.director.authorize(hypothesis, prior_attempts)
        states = [ResearchState.RESEARCH]
        adapter_stages = []
        self._advance(states, ResearchState.HYPOTHESIS)
        critic = self.critic.review(hypothesis)
        self._advance(states, ResearchState.CRITIQUE)
        self._advance(states, ResearchState.IMPLEMENTATION)
        if adapter is not None:
            implementation_passed = bool(adapter.validate_implementation(hypothesis))
            adapter_stages.append("implementation")
        self._advance(states, ResearchState.UNIT_TEST)
        tests_passed = None
        if adapter is not None:
            tests_passed = bool(adapter.run_unit_tests(hypothesis))
            adapter_stages.append("unit_test")
        self._advance(states, ResearchState.BACKTEST)
        if adapter is not None:
            backtest = adapter.backtest(hypothesis)
            adapter_stages.append("backtest")
            if tests_passed is not None and backtest.tests_passed != tests_passed:
                backtest = replace(backtest, tests_passed=tests_passed)
        if backtest is None:
            raise ValueError("a BacktestResult or ResearchExecutionAdapter is required")
        if backtest.dataset != hypothesis.required_data[0]:
            raise ValueError("backtest dataset must match the registered primary dataset")
        review = self.auditor.review(backtest, critic)
        self._advance(states, ResearchState.STATISTICAL_REVIEW)
        self._advance(states, ResearchState.STRESS_TEST)
        if adapter is not None:
            stress_passed = bool(adapter.stress_test(hypothesis, backtest))
            adapter_stages.append("stress_test")
        mean_net = backtest.metrics.get("mean_net")
        ci_high = backtest.metrics.get("confidence_interval_high")
        decisively_negative = (mean_net is not None and ci_high is not None
                               and float(mean_net) < 0 and float(ci_high) < 0)
        if critic.critical or not backtest.data_availability.supports_market_evidence:
            decision = Decision.REJECT
            reason = "critical data-quality/availability objection; synthetic or unverified evidence cannot advance"
        elif not implementation_passed or not backtest.tests_passed:
            decision = Decision.REJECT
            reason = "implementation or unit/parity validation failed"
        elif decisively_negative:
            decision = Decision.REJECT
            reason = "the registered performance interval is wholly negative under the evaluated proxy model"
        elif not review.accepted:
            decision = Decision.INSUFFICIENT_EVIDENCE
            reason = "one or more evidence gates are unmet or inconclusive; no automatic parameter tuning"
        elif not stress_passed:
            decision = Decision.REJECT
            reason = "stress-test gate failed or was not supplied"
        else:
            decision = Decision.PAPER_TEST_CANDIDATE
            reason = "all recorded research gates passed; human approval still required for paper-baseline promotion"
        self._advance(states, ResearchState.DECISION)
        stamp = timestamp or datetime.now(timezone.utc)
        if stamp.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware")
        artifact = {
            "schema_version": 1, "experiment_id": hypothesis.experiment_id,
            "strategy_id": hypothesis.strategy_id, "strategy_version": hypothesis.strategy_version,
            "mode": "RESEARCH_ONLY", "decision": decision.value, "decision_reason": reason,
            "state_history": [state.value for state in states],
            "adapter_stage_order": adapter_stages,
            "hypothesis": hypothesis.to_dict(), "critic": asdict(critic),
            "backtest": {**asdict(backtest), "data_availability": backtest.data_availability.value},
            "statistical_review": asdict(review), "stress_passed": bool(stress_passed),
            "human_promotion_required": True,
            "notice": "A synthetic/fixture cycle is a pipeline demonstration, not market evidence or a profitability claim.",
        }
        if adapter is not None:
            evidence_builder = getattr(adapter, "report_sections", None)
            if callable(evidence_builder):
                artifact["adapter_evidence"] = evidence_builder()
        record = ExperimentRecord(
            experiment_id=hypothesis.experiment_id, strategy_id=hypothesis.strategy_id,
            strategy_version=hypothesis.strategy_version, research_question=hypothesis.research_question,
            hypothesis=hypothesis.hypothesis, dataset=backtest.dataset,
            training_period=backtest.training_period, validation_period=backtest.validation_period,
            test_period=backtest.test_period, parameters=hypothesis.parameters,
            transaction_cost_model=hypothesis.transaction_cost_model, sample_size=backtest.sample_size,
            critic_findings=critic.objections, statistical_findings=review.findings,
            decision=decision, reason=reason, code_version=backtest.code_version,
            timestamp=stamp.isoformat(), state_history=tuple(state.value for state in states),
            artifact_path="",
        )
        return CycleResult(record, critic, backtest, review, stress_passed, artifact)

    @classmethod
    def _advance(cls, states: list[ResearchState], target: ResearchState) -> None:
        current_index = cls._sequence.index(states[-1])
        if current_index + 1 >= len(cls._sequence) or cls._sequence[current_index + 1] is not target:
            raise StateTransitionError(f"invalid research transition {states[-1]} -> {target}")
        states.append(target)
