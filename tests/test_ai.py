"""AI layer: schema validation, fail-closed behaviour, and its strict limits.

No test here contacts a provider. The transport is always a local callable.
"""

import json

import pytest

from app.analysis import ai_analyzer
from app.config.settings import AIConfig, Settings
from app.market_data.models import (
    AIDecision, AIDecisionKind, Candidate, Confidence, EvidenceItem,
    EvidenceResult, HealthReport, LevelSet, MarketSnapshot, OptionMetrics,
    Regime, SignalDecision, StructureSnapshot, TechnicalSnapshot,
    VolatilitySnapshot,
)

from tests.conftest import ist


ACTIVE_AI = AIConfig(enabled=True, provider="anthropic",
                     anthropic_api_key="test-key-not-real")


def snapshot() -> MarketSnapshot:
    return MarketSnapshot(
        timestamp=ist(11, 35), candle_start=ist(11, 30), spot=24_900.0,
        underlying_key="NSE_INDEX|Nifty 50", expiry="2026-10-01",
        regime=Regime.TRENDING_UP, structure=StructureSnapshot(),
        technical=TechnicalSnapshot(ema_fast=24_920.0, vwap=24_870.0, rsi=62.0,
                                   atr=40.0, ready=True),
        levels=LevelSet(), volatility=VolatilitySnapshot(vix=13.0),
        option_metrics=OptionMetrics(atm_strike=24_900.0, pcr_oi=1.4),
        option_chain=None, health=HealthReport(),
    )


def signal(candidate=Candidate.CALL_CANDIDATE) -> SignalDecision:
    items = (
        EvidenceItem("structure", "structure", "BULLISH", 2.0, "higher highs and higher lows"),
        EvidenceItem("vwap", "vwap", "BULLISH", 1.0, "price is 0.75 ATR above VWAP"),
        EvidenceItem("call OI resistance", "option_chain", "BEARISH", 1.0, "heavy call OI above"),
    )
    return SignalDecision(
        timestamp=ist(11, 35), candidate=candidate, bullish_score=6.0,
        bearish_score=2.0, evidence=EvidenceResult(6.0, 2.0, items),
        confidence=Confidence.MODERATE,
    )


def valid_json(decision="CALL_SETUP", confidence="HIGH") -> str:
    return json.dumps({
        "decision": decision, "confidence": confidence,
        "supporting_reasons": ["Structure and VWAP agree"],
        "conflicting_reasons": ["Call open interest sits overhead"],
        "risk_flags": ["Late in the session"],
        "invalidation_conditions": ["A close back below VWAP"],
    })


# ---------------------------------------------------------- schema validation

def test_a_valid_response_parses_completely():
    result = ai_analyzer.parse_response(valid_json())
    assert result.raw_valid is True
    assert result.decision is AIDecisionKind.CALL_SETUP
    assert result.confidence is Confidence.HIGH
    assert result.supporting_reasons == ("Structure and VWAP agree",)
    assert result.risk_flags == ("Late in the session",)
    assert result.invalidation_conditions == ("A close back below VWAP",)


def test_a_markdown_fenced_response_is_tolerated():
    fenced = "```json\n" + valid_json() + "\n```"
    assert ai_analyzer.parse_response(fenced).decision is AIDecisionKind.CALL_SETUP


def test_surrounding_prose_is_tolerated():
    noisy = "Here is my review:\n" + valid_json() + "\nHope that helps."
    assert ai_analyzer.parse_response(noisy).raw_valid is True


@pytest.mark.parametrize("raw", [
    "", "   ", "not json at all", "{", "[]", "null",
    '{"decision": "MAYBE", "confidence": "HIGH"}',
    '{"confidence": "HIGH"}',
    '{"decision": 42}',
])
def test_malformed_output_becomes_no_trade(raw):
    """Stated requirement: malformed AI output means NO_TRADE."""
    result = ai_analyzer.parse_response(raw)
    assert result.decision is AIDecisionKind.NO_TRADE
    assert result.raw_valid is False
    assert result.error


def test_an_odd_confidence_rejects_the_response():
    raw = json.dumps({"decision": "PUT_SETUP", "confidence": "VERY HIGH",
                      "supporting_reasons": [], "conflicting_reasons": [],
                      "risk_flags": [], "invalidation_conditions": []})
    result = ai_analyzer.parse_response(raw)
    assert result.raw_valid is False
    assert result.decision is AIDecisionKind.NO_TRADE
    assert result.confidence is Confidence.LOW


def test_non_string_reasons_are_discarded():
    raw = json.dumps({"decision": "NO_TRADE", "confidence": "LOW",
                      "supporting_reasons": [1, None, {"a": 1}, "a real reason"],
                      "conflicting_reasons": "a single string",
                      "risk_flags": None, "invalidation_conditions": []})
    result = ai_analyzer.parse_response(raw)
    assert result.raw_valid is False
    assert result.supporting_reasons == ()
    assert result.conflicting_reasons == ()
    assert result.risk_flags == ()


def test_reason_lists_are_capped():
    raw = json.dumps({"decision": "NO_TRADE", "confidence": "LOW",
                      "supporting_reasons": [f"reason {index}" for index in range(50)],
                      "conflicting_reasons": [], "risk_flags": [],
                      "invalidation_conditions": []})
    assert len(ai_analyzer.parse_response(raw).supporting_reasons) <= 6


# ----------------------------------------------------- no invented market data

def test_the_schema_has_nowhere_to_put_a_fabricated_number():
    """The response contract is strings and enums only."""
    result = ai_analyzer.parse_response(valid_json())
    for value in (result.supporting_reasons + result.conflicting_reasons
                  + result.risk_flags + result.invalidation_conditions):
        assert isinstance(value, str)


def test_a_reason_quoting_an_unsupplied_level_is_dropped():
    payload = {"spot": 24900.0, "levels": {"nearest_resistance": 25000.0}}
    raw = json.dumps({"decision": "CALL_SETUP", "confidence": "HIGH",
                      "supporting_reasons": ["Resistance sits at 25140"],
                      "conflicting_reasons": [], "risk_flags": [],
                      "invalidation_conditions": []})
    result = ai_analyzer.parse_response(raw, payload)
    assert result.supporting_reasons == ()


def test_a_reason_quoting_a_supplied_level_is_kept():
    payload = {"spot": 24900.0, "levels": {"nearest_resistance": 25000.0}}
    raw = json.dumps({"decision": "CALL_SETUP", "confidence": "HIGH",
                      "supporting_reasons": ["Resistance sits at 25000"],
                      "conflicting_reasons": [], "risk_flags": [],
                      "invalidation_conditions": []})
    result = ai_analyzer.parse_response(raw, payload)
    assert result.supporting_reasons == ("Resistance sits at 25000",)


def test_unsupplied_small_numbers_are_removed_too():
    payload = {"spot": 24900.0}
    raw = json.dumps({"decision": "CALL_SETUP", "confidence": "HIGH",
                      "supporting_reasons": ["RSI at 62 with a 5 minute close"],
                      "conflicting_reasons": [], "risk_flags": [],
                      "invalidation_conditions": []})
    assert not ai_analyzer.parse_response(raw, payload).supporting_reasons


# ---------------------------------------------------------------- the payload

def test_the_payload_is_a_structured_summary_not_ticks():
    payload = ai_analyzer.build_payload(snapshot(), signal())
    assert set(payload) >= {"timestamp", "spot", "market_regime", "market_structure",
                            "technical", "levels", "vix", "option_chain_summary",
                            "candidate", "bullish_score", "bearish_score",
                            "supporting_evidence", "conflicting_evidence"}
    assert "ticks" not in payload and "candles" not in payload
    # Must survive JSON encoding, since that is how it is transmitted.
    assert json.loads(json.dumps(payload, default=str))["spot"] == 24_900.0


def test_the_payload_splits_evidence_by_the_candidate_direction():
    payload = ai_analyzer.build_payload(snapshot(), signal(Candidate.CALL_CANDIDATE))
    assert any("higher highs" in item for item in payload["supporting_evidence"])
    assert any("call OI" in item for item in payload["conflicting_evidence"])

    flipped = ai_analyzer.build_payload(snapshot(), signal(Candidate.PUT_CANDIDATE))
    assert any("call OI" in item for item in flipped["supporting_evidence"])


def test_the_payload_warns_against_treating_scores_as_probabilities():
    payload = ai_analyzer.build_payload(snapshot(), signal())
    assert "not" in payload["note"] and "probabilities" in payload["note"]


# --------------------------------------------------------------- call gating

def test_ai_is_not_called_for_an_obvious_no_trade():
    assert ai_analyzer.should_call(signal(Candidate.NO_TRADE), ACTIVE_AI) is False


def test_ai_is_called_for_a_candidate():
    assert ai_analyzer.should_call(signal(Candidate.CALL_CANDIDATE), ACTIVE_AI) is True


def test_ai_is_called_on_a_regime_transition():
    assert ai_analyzer.should_call(signal(Candidate.NO_TRADE), ACTIVE_AI,
                                   regime_changed=True) is True


def test_diagnostic_mode_calls_on_no_trade():
    diagnostic = AIConfig(enabled=True, provider="anthropic",
                          anthropic_api_key="k", call_on_no_trade=True)
    assert ai_analyzer.should_call(signal(Candidate.NO_TRADE), diagnostic) is True


def test_nothing_is_called_when_ai_is_disabled():
    assert ai_analyzer.should_call(signal(), AIConfig()) is False


def test_ai_is_inactive_without_a_key():
    assert AIConfig(enabled=True, provider="anthropic").is_active() is False
    assert AIConfig(enabled=True, provider="none", anthropic_api_key="k").is_active() is False
    assert AIConfig(enabled=False, provider="anthropic", anthropic_api_key="k").is_active() is False
    assert ACTIVE_AI.is_active() is True


# ------------------------------------------------------------- analyser runtime

def test_the_analyser_returns_a_parsed_decision():
    analyser = ai_analyzer.LLMAnalyzer(ACTIVE_AI, lambda system, payload, config: valid_json())
    result = analyser.analyse(snapshot(), signal())
    assert result.raw_valid is True
    assert result.decision is AIDecisionKind.CALL_SETUP
    assert result.latency_seconds is not None
    assert analyser.calls_today == 1


def test_a_provider_exception_never_propagates():
    def boom(system, payload, config):
        raise TimeoutError("provider timed out")

    analyser = ai_analyzer.LLMAnalyzer(ACTIVE_AI, boom)
    result = analyser.analyse(snapshot(), signal())
    assert result.raw_valid is False
    assert result.decision is AIDecisionKind.NO_TRADE
    assert result.error == "TimeoutError"


def test_an_import_error_in_a_transport_is_contained():
    def missing(system, payload, config):
        raise ImportError("no sdk installed")

    result = ai_analyzer.LLMAnalyzer(ACTIVE_AI, missing).analyse(snapshot(), signal())
    assert result.raw_valid is False


def test_repeated_failures_disable_the_analyser():
    def boom(system, payload, config):
        raise RuntimeError("down")

    analyser = ai_analyzer.LLMAnalyzer(ACTIVE_AI, boom)
    for _ in range(3):
        analyser.analyse(snapshot(), signal())
    assert analyser.available() is False


def test_the_daily_call_budget_is_enforced():
    config = AIConfig(enabled=True, provider="anthropic", anthropic_api_key="k",
                      max_calls_per_day=2)
    analyser = ai_analyzer.LLMAnalyzer(config, lambda s, p, c: valid_json())
    analyser.analyse(snapshot(), signal())
    analyser.analyse(snapshot(), signal())
    assert analyser.available() is False
    assert analyser.analyse(snapshot(), signal()).available is False

    analyser.reset_daily_counters()
    assert analyser.available() is True


def test_the_disabled_analyser_is_a_safe_no_op():
    analyser = ai_analyzer.DisabledAnalyzer()
    assert analyser.available() is False
    result = analyser.analyse(snapshot(), signal())
    assert result.available is False and result.decision is AIDecisionKind.NO_TRADE


def test_the_factory_returns_a_disabled_analyser_without_configuration():
    assert isinstance(ai_analyzer.build(Settings()), ai_analyzer.DisabledAnalyzer)


def test_the_factory_returns_a_live_analyser_with_a_transport():
    analyser = ai_analyzer.build(Settings(), transport=lambda s, p, c: valid_json())
    assert isinstance(analyser, ai_analyzer.LLMAnalyzer)


# ------------------------------------------------------- combining the layers

def active_settings() -> Settings:
    return Settings(ai=ACTIVE_AI)


def test_ai_agreement_keeps_the_candidate():
    result = ai_analyzer.parse_response(valid_json("CALL_SETUP"))
    candidate, notes = ai_analyzer.apply(signal(), result, active_settings())
    assert candidate is Candidate.CALL_CANDIDATE
    assert any("AI agrees" in note for note in notes)


def test_an_ai_no_trade_suppresses_the_entry():
    result = ai_analyzer.parse_response(valid_json("NO_TRADE"))
    candidate, notes = ai_analyzer.apply(signal(), result, active_settings())
    assert candidate is Candidate.NO_TRADE
    assert any("NO_TRADE" in note for note in notes)


def test_an_opposite_ai_direction_is_treated_as_a_conflict():
    result = ai_analyzer.parse_response(valid_json("PUT_SETUP"))
    candidate, notes = ai_analyzer.apply(signal(Candidate.CALL_CANDIDATE), result,
                                         active_settings())
    assert candidate is Candidate.NO_TRADE
    assert any("opposite" in note for note in notes)


def test_ai_can_never_create_a_setup_the_engine_rejected():
    """The central asymmetry: the AI narrows, it never widens."""
    result = ai_analyzer.parse_response(valid_json("CALL_SETUP"))
    candidate, notes = ai_analyzer.apply(signal(Candidate.NO_TRADE), result,
                                         active_settings())
    assert candidate is Candidate.NO_TRADE
    assert any("deterministic layer wins" in note for note in notes)


def test_invalid_ai_output_suppresses_the_entry():
    candidate, notes = ai_analyzer.apply(signal(), ai_analyzer.parse_response("junk"),
                                         active_settings())
    assert candidate is Candidate.NO_TRADE
    assert any("invalid" in note for note in notes)


def test_an_unavailable_ai_leaves_the_deterministic_decision_standing():
    """The application must still run and alert when AI is down."""
    unavailable = AIDecision(available=False, error="provider down")
    candidate, notes = ai_analyzer.apply(signal(), unavailable, active_settings())
    assert candidate is Candidate.CALL_CANDIDATE
    assert any("unavailable" in note for note in notes)


def test_a_disabled_ai_leaves_the_deterministic_decision_standing():
    candidate, notes = ai_analyzer.apply(signal(), AIDecision(), Settings())
    assert candidate is Candidate.CALL_CANDIDATE
    assert any("disabled" in note for note in notes)


def test_agrees_with_is_direction_aware():
    call = ai_analyzer.parse_response(valid_json("CALL_SETUP"))
    from app.market_data.models import Direction
    assert call.agrees_with(Direction.CALL) is True
    assert call.agrees_with(Direction.PUT) is False
    assert call.agrees_with(None) is False


def test_the_system_prompt_forbids_inventing_values_and_percentages():
    prompt = ai_analyzer.SYSTEM_PROMPT
    assert "Never state a price" in prompt
    assert "cannot create a setup" in prompt
    assert "NOT a probability" in prompt
    assert "percentage" in prompt
