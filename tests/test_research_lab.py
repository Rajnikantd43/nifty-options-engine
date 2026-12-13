import csv
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from research.lab.contracts import BacktestResult, DataAvailability, Decision, ResearchState
from research.lab.demo import SyntheticDemoAdapter, run_demo, sample_backtest, sample_hypothesis
from research.lab.orchestrator import (
    BoundedResearchOrchestrator, ResearchBudgetExceeded, StateTransitionError,
)
from research.lab.registry import RegistryError, append_record, read_records, write_immutable_json


STAMP = datetime(2026, 10, 12, 12, tzinfo=timezone.utc)


def cycle(tmp_path):
    hypothesis = sample_hypothesis("TEST-SYNTH-001")
    return BoundedResearchOrchestrator().run(hypothesis, sample_backtest(), timestamp=STAMP)


def test_synthetic_end_to_end_cycle_visits_every_stage_and_rejects(tmp_path):
    result = cycle(tmp_path)

    assert result.record.decision is Decision.REJECT
    assert result.record.state_history == tuple(state.value for state in ResearchState)
    assert result.backtest.data_availability is DataAvailability.SYNTHETIC
    assert any("synthetic" in finding.lower() for finding in result.statistical_review.findings)
    assert result.artifact["human_promotion_required"] is True
    assert "no profitability conclusion" not in result.artifact["notice"].lower()


def test_real_data_candidate_fails_closed_without_sample_weeks_and_ci():
    hypothesis = replace(sample_hypothesis("TEST-LOW-N"), data_availability=DataAvailability.AVAILABLE)
    result = BacktestResult(
        dataset="synthetic_fixture_v1", data_availability=DataAvailability.AVAILABLE,
        training_period="IS", validation_period="validation", test_period="locked test",
        sample_size=12, independent_weeks=8,
        metrics={"mean_net": 1.0, "confidence_interval_low": 0.1, "confidence_interval_high": 2.0},
        cost_sensitivity={"doubled_cost_mean_net": 0.5}, complete_path_fraction=1.0,
        code_version="test", input_fingerprint="fingerprint", tests_passed=True,
    )
    cycle_result = BoundedResearchOrchestrator().run(hypothesis, result, timestamp=STAMP)

    assert cycle_result.record.decision is Decision.INSUFFICIENT_EVIDENCE
    assert any("below 80" in finding for finding in cycle_result.statistical_review.findings)
    assert any("below 30" in finding for finding in cycle_result.statistical_review.findings)


def test_family_budget_is_hard_bounded():
    with pytest.raises(ValueError):
        BoundedResearchOrchestrator().director.__class__(4)
    with pytest.raises(ResearchBudgetExceeded):
        BoundedResearchOrchestrator().run(sample_hypothesis("BUDGET-1"), sample_backtest(),
                                          prior_attempts=3, timestamp=STAMP)


def test_invalid_state_transition_is_rejected():
    states = [ResearchState.RESEARCH]
    with pytest.raises(StateTransitionError):
        BoundedResearchOrchestrator._advance(states, ResearchState.BACKTEST)


def test_registry_is_idempotent_and_refuses_mutation(tmp_path):
    result = cycle(tmp_path)
    path = tmp_path / "experiments" / "registry.csv"
    assert append_record(path, result.record) is True
    assert append_record(path, result.record) is False
    assert len(read_records(path)) == 1

    changed = replace(result.record, reason="attempt to rewrite the original verdict")
    with pytest.raises(RegistryError, match="different evidence"):
        append_record(path, changed)


def test_artifacts_are_immutable(tmp_path):
    path = write_immutable_json(tmp_path, "run.json", {"decision": "REJECT"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"decision": "REJECT"}
    with pytest.raises(RegistryError, match="already exists"):
        write_immutable_json(tmp_path, "run.json", {"decision": "PAPER_TEST_CANDIDATE"})


def test_demo_writes_registry_and_artifact_under_requested_root(tmp_path):
    result = run_demo(tmp_path)
    registry = tmp_path / "experiments" / "registry.csv"
    artifact = Path(result["artifact_path"])
    assert result["decision"] == "REJECT"
    assert registry.exists() and artifact.exists()
    assert (tmp_path / "hypotheses" / (artifact.stem + ".json")).exists()
    assert (tmp_path / "strategy_versions" / "DEMO-S1" / "0.1.0.json").exists()
    assert artifact.parent.name == "reports"
    assert (tmp_path / "rejected" / artifact.name).exists()
    assert result["adapter_stage_order"] == ["implementation", "unit_test", "backtest", "stress_test"]
    with registry.open("r", newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1 and rows[0]["decision"] == "REJECT"


def test_persistent_registry_enforces_family_attempt_budget(tmp_path):
    registry = tmp_path / "experiments" / "registry.csv"
    lab = BoundedResearchOrchestrator(registry_path=registry, artifact_root=tmp_path)
    for index in range(3):
        hypothesis = replace(sample_hypothesis(f"FAMILY-TRY-{index}"),
                             strategy_version=f"0.1.{index}")
        lab.run_and_record(hypothesis, sample_backtest(), timestamp=STAMP)
    with pytest.raises(ResearchBudgetExceeded):
        hypothesis = replace(sample_hypothesis("FAMILY-TRY-4"), strategy_version="0.1.4")
        lab.run_and_record(hypothesis, sample_backtest(), timestamp=STAMP)


def test_candidate_requires_oos_locked_holdout_independent_and_multiplicity_gates():
    hypothesis = replace(sample_hypothesis("TEST-CANDIDATE"),
                         data_availability=DataAvailability.AVAILABLE)
    result = BacktestResult(
        dataset="synthetic_fixture_v1", data_availability=DataAvailability.AVAILABLE,
        training_period="IS", validation_period="validation", test_period="locked forward",
        sample_size=100, independent_weeks=40,
        metrics={"mean_net": 2.0, "confidence_interval_low": 0.5, "confidence_interval_high": 3.0},
        cost_sensitivity={"doubled_cost_mean_net": 0.5}, complete_path_fraction=1.0,
        code_version="test", input_fingerprint="fingerprint", tests_passed=True,
        baseline_metrics={"mean_net": 0.1}, oos_gate_passed=True, final_holdout_locked=True,
        final_holdout_access_count=1, independent_review_passed=True, multiple_testing_reviewed=True,
    )
    outcome = BoundedResearchOrchestrator().run(hypothesis, result, stress_passed=True, timestamp=STAMP)

    # This contract can produce only a candidate label; the system has no promotion action.
    assert outcome.record.decision is Decision.PAPER_TEST_CANDIDATE
    assert outcome.artifact["human_promotion_required"] is True


def test_unmet_evidence_gates_are_not_mislabeled_as_revise():
    hypothesis = replace(sample_hypothesis("INSUFFICIENT-EVIDENCE"),
                         data_availability=DataAvailability.AVAILABLE)
    result = replace(sample_backtest(), data_availability=DataAvailability.AVAILABLE,
                     metrics={"mean_net": 0.2, "confidence_interval_low": -0.3,
                              "confidence_interval_high": 0.7}, tests_passed=True)

    outcome = BoundedResearchOrchestrator().run(hypothesis, result, stress_passed=True, timestamp=STAMP)

    assert outcome.record.decision is Decision.INSUFFICIENT_EVIDENCE


def test_execution_adapter_runs_in_registered_order_and_cannot_promote_synthetic():
    adapter = SyntheticDemoAdapter()
    outcome = BoundedResearchOrchestrator().run(
        sample_hypothesis("ADAPTER-ORDER"), adapter=adapter, timestamp=STAMP)

    assert adapter.calls == ["implementation", "unit_test", "backtest", "stress_test"]
    assert outcome.artifact["adapter_stage_order"] == adapter.calls
    assert outcome.record.decision is Decision.REJECT