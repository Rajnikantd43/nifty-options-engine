"""Versioned contracts for the NIFTY quant research loop.

Agent contracts are data-only. Models may draft hypotheses or critique text in
future adapters, but deterministic gates own every transition and decision.
"""

from dataclasses import asdict, dataclass, field
from enum import StrEnum
import json
import re
from typing import Any


class ResearchState(StrEnum):
    RESEARCH = "RESEARCH"
    HYPOTHESIS = "HYPOTHESIS"
    CRITIQUE = "CRITIQUE"
    IMPLEMENTATION = "IMPLEMENTATION"
    UNIT_TEST = "UNIT_TEST"
    BACKTEST = "BACKTEST"
    STATISTICAL_REVIEW = "STATISTICAL_REVIEW"
    STRESS_TEST = "STRESS_TEST"
    DECISION = "DECISION"


class Decision(StrEnum):
    REJECT = "REJECT"
    REVISE = "REVISE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    PAPER_TEST_CANDIDATE = "PAPER_TEST_CANDIDATE"


class DataAvailability(StrEnum):
    REAL_RECORDED = "REAL_RECORDED"
    PROVIDER_HISTORICAL = "PROVIDER_HISTORICAL"
    DERIVED = "DERIVED"
    UNVERIFIED = "UNVERIFIED"
    AVAILABLE = "AVAILABLE"
    PARTIAL = "PARTIAL"
    UNAVAILABLE = "UNAVAILABLE"
    SYNTHETIC = "SYNTHETIC"

    @property
    def supports_market_evidence(self) -> bool:
        return self in {self.REAL_RECORDED, self.PROVIDER_HISTORICAL, self.AVAILABLE}


@dataclass(frozen=True)
class Hypothesis:
    experiment_id: str
    strategy_id: str
    strategy_version: str
    research_question: str
    hypothesis: str
    rationale: str
    market_regime: str
    required_data: tuple[str, ...]
    data_availability: DataAvailability
    entry_rule: str
    exit_rule: str
    stop_rule: str
    sizing_assumption: str
    contract_selection: str
    transaction_cost_model: str
    failure_modes: tuple[str, ...]
    falsifiable_prediction: str
    minimum_evidence: str
    training_period: str
    validation_period: str
    test_period: str
    parameters: dict[str, Any] = field(default_factory=dict)
    post_hoc: bool = False

    def __post_init__(self):
        for name in ("experiment_id", "strategy_id", "strategy_version"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", getattr(self, name)):
                raise ValueError(f"invalid {name}")
        for name in ("research_question", "hypothesis", "rationale", "entry_rule", "exit_rule",
                     "stop_rule", "sizing_assumption", "contract_selection", "transaction_cost_model",
                     "falsifiable_prediction", "minimum_evidence"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} is required")
        if not self.required_data:
            raise ValueError("required_data must name at least one dataset")
        if not self.failure_modes:
            raise ValueError("failure_modes must be documented")

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["data_availability"] = self.data_availability.value
        return result


@dataclass(frozen=True)
class CriticReview:
    objections: tuple[str, ...]
    critical: bool
    baseline_required: bool = True
    data_leakage_reviewed: bool = False
    rationale: str = ""


@dataclass(frozen=True)
class BacktestResult:
    dataset: str
    data_availability: DataAvailability
    training_period: str
    validation_period: str
    test_period: str
    sample_size: int
    independent_weeks: int
    metrics: dict[str, float | int | None]
    cost_sensitivity: dict[str, float | int | None]
    complete_path_fraction: float | None
    code_version: str
    input_fingerprint: str
    tests_passed: bool
    limitations: tuple[str, ...] = ()
    baseline_metrics: dict[str, float | int | None] = field(default_factory=dict)
    oos_gate_passed: bool = False
    final_holdout_locked: bool = False
    final_holdout_access_count: int = 0
    independent_review_passed: bool = False
    multiple_testing_reviewed: bool = False

    def __post_init__(self):
        if self.sample_size < 0 or self.independent_weeks < 0:
            raise ValueError("sample counts cannot be negative")
        if self.complete_path_fraction is not None and not 0 <= self.complete_path_fraction <= 1:
            raise ValueError("complete_path_fraction must be in [0, 1]")
        if self.final_holdout_access_count < 0:
            raise ValueError("final_holdout_access_count cannot be negative")


@dataclass(frozen=True)
class StatisticalReview:
    accepted: bool
    findings: tuple[str, ...]
    mean_net: float | None
    confidence_interval_low: float | None
    confidence_interval_high: float | None
    sample_size: int
    independent_weeks: int
    status: str


@dataclass(frozen=True)
class ExperimentRecord:
    experiment_id: str
    strategy_id: str
    strategy_version: str
    research_question: str
    hypothesis: str
    dataset: str
    training_period: str
    validation_period: str
    test_period: str
    parameters: dict[str, Any]
    transaction_cost_model: str
    sample_size: int
    critic_findings: tuple[str, ...]
    statistical_findings: tuple[str, ...]
    decision: Decision
    reason: str
    code_version: str
    timestamp: str
    state_history: tuple[str, ...]
    artifact_path: str

    def to_csv_row(self) -> dict[str, str]:
        result = asdict(self)
        result["decision"] = self.decision.value
        for key, value in result.items():
            if isinstance(value, (dict, list, tuple)):
                result[key] = json.dumps(value, sort_keys=True, separators=(",", ":"))
        return {key: str(value) for key, value in result.items()}


@dataclass(frozen=True)
class CycleResult:
    record: ExperimentRecord
    critic: CriticReview
    backtest: BacktestResult
    statistical_review: StatisticalReview
    stress_passed: bool
    artifact: dict[str, Any]
