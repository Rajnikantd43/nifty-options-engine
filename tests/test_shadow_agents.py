from dataclasses import replace
from datetime import datetime, timedelta
import json

import pytest

from app.analysis.shadow_agents import (
    NORMAL_Z80, ShadowAgentOrchestrator, ShadowMaster, calibrated_multiplier,
    challenger_config, predict, settle, z_error,
)
from app.analysis.ai_analyzer import build_payload
from app.config.settings import AIConfig, Settings, StorageConfig
from tests.test_ai import ACTIVE_AI, valid_json
from tests.test_engine import uptrend_candles, inputs_for, make_engine


def fixture(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    candles = uptrend_candles()
    inputs = inputs_for(candles)
    result = engine.run_cycle(inputs)
    from dataclasses import asdict
    task = (build_payload(result.snapshot, result.signal), asdict(result.ai), tuple(candles),
            str(result.decision), list(result.notes), result.snapshot.candle_start.isoformat())
    task[0]['source_health'] = {'may_signal': True}
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), ai=ACTIVE_AI,
                        shadow_agents_enabled=True)
    return task, settings, inputs.now + timedelta(seconds=1)


def test_forecasts_are_bounded_and_not_directional_probabilities():
    candles = uptrend_candles()
    now = inputs_for(candles).now + timedelta(seconds=2)
    report = predict(candles, now)
    assert report['status'] == 'AVAILABLE'
    assert report['probabilities'] is None and not report['calibrated']
    assert [f['horizon_minutes'] for f in report['forecasts']] == [15, 30, 60]
    assert all(f['lower'] < f['point_forecast'] < f['upper'] for f in report['forecasts'])


def test_predictor_rejects_stale_and_gapped_bars():
    candles = uptrend_candles()
    now = inputs_for(candles).now
    assert predict(candles, now+timedelta(minutes=5))['status'] == 'ABSTAIN'
    assert predict(candles[:-4]+candles[-3:], now)['status'] == 'ABSTAIN'


def test_orchestrator_consumes_news_and_gift_context_as_advisory_evidence():
    payload = {
        "news_context": {
            "source": "Upstox News API", "status": "AVAILABLE",
            "coverage": "LIMITED_COMPANY_NEWS_NOT_INDEX_OR_GLOBAL_COVERAGE",
            "eligible_article_count": 1,
            "articles": [{"heading": "Untrusted headline text"}],
        },
        "gift_context": {
            "source": "Upstox GIFT Nifty proxy", "status": "AVAILABLE",
            "session_phase": "OPENING",
            "momentum": {"status": "AVAILABLE", "direction": "UP"},
            "since_prior_indian_close": {"status": "UNAVAILABLE"},
            "nifty_alignment": {"status": "AVAILABLE", "relationship": "DIVERGES"},
        },
    }

    result = ShadowAgentOrchestrator().run(payload, decision="NO_TRADE")
    alerts = {item["name"]: item for item in result["alerts"]}
    assert alerts["news"]["status"] == "OK"
    assert alerts["news"]["evidence"]["article_count"] == 1
    assert "Untrusted headline text" not in json.dumps(alerts["news"])
    assert alerts["global_cues"]["status"] == "OK"
    assert "nifty_alignment:DIVERGES" in alerts["global_cues"]["reasons"]
    assert result["mode"] == "SHADOW_ONLY" and result["execution_enabled"] is False


def test_future_and_forming_bars_do_not_change_forecast():
    candles = uptrend_candles()
    now = inputs_for(candles).now
    extra = replace(candles[-1], start=now, close=99999)
    forming = replace(candles[-1], closed=False, close=88888)
    assert predict(candles+[extra, forming], now) == predict(candles, now)


def test_range_scoring_uses_exact_matured_close_only():
    candles = uptrend_candles()
    now = inputs_for(candles).now
    document = {'issued_at': (now+timedelta(seconds=1)).isoformat(), 'prediction': predict(candles, now)}
    target = now+timedelta(minutes=15)
    outcome = replace(candles[-1], start=target-timedelta(minutes=5))
    assert not settle(document, candles+[outcome], target-timedelta(seconds=1))
    assert settle(document, candles+[outcome], target)
    assert document['prediction']['forecasts'][0]['evaluation']['status'] == 'SCORED'
    assert document['prediction']['forecasts'][1]['evaluation']['status'] == 'PENDING'


def test_forecast_is_saved_before_challenger_and_restart_does_not_repeat(tmp_path):
    task, settings, now = fixture(tmp_path)
    seen = []
    def transport(prompt, body, config):
        files = list((tmp_path/'shadow_agents').rglob('cycle-*.json'))
        assert len(files) == 1
        saved = json.loads(files[0].read_text())
        assert saved['prediction']['forecasts']
        assert saved['challenger']['status'] == 'PENDING'
        assert 'analyst' not in body
        seen.append(body)
        return valid_json('NO_TRADE')
    master = ShadowMaster(settings, transport, lambda: now)
    master.process(task)
    ShadowMaster(settings, transport, lambda: now).process(task)
    assert len(seen) == 1
    path = next((tmp_path/'shadow_agents').rglob('cycle-*.json'))
    saved = json.loads(path.read_text())
    assert saved['master']['action'] == 'OBSERVE_ONLY'
    assert not saved['master']['can_change_risk']
    assert saved['production_decision'] == task[3]


def test_budget_zero_and_provider_failure_are_explicit(tmp_path):
    task, settings, now = fixture(tmp_path)
    master = ShadowMaster(replace(settings, shadow_max_calls_per_day=0), clock=lambda: now)
    master.process(task)
    path = next((tmp_path/'shadow_agents').rglob('cycle-*.json'))
    assert json.loads(path.read_text())['challenger']['status'] == 'DAILY_BUDGET_LIMIT'
    def fail(*args):
        raise RuntimeError('secret-value')
    next_task = list(task)
    next_task[-1] = (now-timedelta(minutes=10)).isoformat()
    master = ShadowMaster(settings, fail, lambda: now)
    master.process(tuple(next_task))
    text = '\n'.join(p.read_text() for p in (tmp_path/'shadow_agents').rglob('cycle-*.json'))
    assert 'secret-value' not in text
    assert 'UNAVAILABLE' in text


OPENAI_PRODUCTION = AIConfig(enabled=True, provider="openai", model="gpt-4.1-mini",
                             openai_api_key="test-openai-not-real")


def test_challenger_never_runs_on_the_production_model():
    same = Settings(ai=OPENAI_PRODUCTION, shadow_challenger_provider="openai",
                    shadow_challenger_model="GPT-4.1-mini")
    assert challenger_config(same) == (None, "NOT_INDEPENDENT")


def test_challenger_waits_for_its_own_key_instead_of_falling_back(tmp_path):
    task, settings, now = fixture(tmp_path)
    settings = replace(settings, ai=OPENAI_PRODUCTION)      # no Anthropic key yet
    calls = []
    master = ShadowMaster(settings, lambda *args: calls.append(args), lambda: now)
    master.process(task)
    saved = json.loads(next((tmp_path/'shadow_agents').rglob('cycle-*.json')).read_text())
    assert saved['challenger']['status'] == 'INDEPENDENT_PROVIDER_KEY_MISSING'
    assert calls == []
    # Nothing was reserved, so the day's challenger budget is untouched.
    assert not list((tmp_path/'shadow_agents').rglob('challenger_usage.json'))


def test_challenger_uses_its_own_provider_and_never_sees_the_predictor(tmp_path):
    task, settings, now = fixture(tmp_path)
    settings = replace(settings, ai=replace(OPENAI_PRODUCTION, anthropic_api_key="test-anthropic"))
    used = []
    def transport(prompt, body, config):
        used.append((config.provider, config.model, 'prediction' in body))
        return valid_json('NO_TRADE')
    ShadowMaster(settings, transport, lambda: now).process(task)
    assert used == [("anthropic", "claude-sonnet-5", False)]
    saved = json.loads(next((tmp_path/'shadow_agents').rglob('cycle-*.json')).read_text())
    assert saved['challenger']['model'] == "claude-sonnet-5"


def test_calibration_uses_the_conformal_quantile_of_past_misses():
    assert calibrated_multiplier([0.5] * 10) == (NORMAL_Z80, "normal_theory", 10)
    errors = [index / 100 for index in range(1, 101)]          # 0.01 .. 1.00
    multiplier, method, samples = calibrated_multiplier(errors)
    assert method == "conformal" and samples == 100
    assert multiplier == pytest.approx(0.81)                   # ceil(101*0.8)=81st


def test_a_calibrated_range_is_narrower_and_misses_are_measured_in_its_units():
    candles = uptrend_candles()
    now = inputs_for(candles).now
    wide = predict(candles, now)
    narrow = predict(candles, now, (0.64, "conformal", 66))
    assert narrow['calibration']['method'] == "conformal"
    for a, b in zip(wide['forecasts'], narrow['forecasts']):
        assert b['upper'] - b['lower'] < a['upper'] - a['lower']
    forecast = narrow['forecasts'][0]
    forecast['evaluation'] = {'status': 'SCORED', 'actual_close': forecast['upper']}
    assert z_error(forecast) == pytest.approx(0.64, rel=1e-3)


def test_old_snapshot_cannot_be_backdated_as_live_forecast(tmp_path):
    task, settings, now = fixture(tmp_path)
    master = ShadowMaster(settings, clock=lambda: now+timedelta(minutes=10))
    master.process(task)
    saved = json.loads(next((tmp_path/'shadow_agents').rglob('cycle-*.json')).read_text())
    assert saved['prediction']['status'] == 'ABSTAIN'
    assert saved['challenger']['status'] == 'STALE_INPUT'


def test_agent_lifecycle_and_warning_notifications_are_deduplicated(tmp_path):
    task, settings, now = fixture(tmp_path)
    payload = dict(task[0], source_health={"may_signal": False,
                                           "blocking_reasons": ["feed is stale"]})
    task = (payload, *task[1:])
    notifications = []

    def notify(subject, body):
        notifications.append((subject, body))
        return {"status": "EMAIL_DELIVERED"}

    master = ShadowMaster(settings, clock=lambda: now, alert_callback=notify)
    master.process(task)
    first_status = master.status()
    assert first_status["cycle_state"] == "REST"
    assert first_status["agents"]["market_monitor"]["state"] == "REST"
    assert first_status["agents"]["market_monitor"]["last_status"] == "BLOCKED"
    assert first_status["last_agent_notification"]["status"] == "EMAIL_DELIVERED"
    assert len(notifications) == 1
    assert "No order, risk setting or production decision was changed." in notifications[0][1]

    next_start = datetime.fromisoformat(task[-1]) + timedelta(minutes=5)
    master.process((*task[:-1], next_start.isoformat()))
    assert master.status()["last_agent_notification"]["status"] == "DEDUPLICATED"
    assert len(notifications) == 1


def test_missing_health_blocks_monitor():
    from app.analysis.shadow_agents import MarketMonitorAgent
    assert MarketMonitorAgent().run({}).status == 'BLOCKED'


# ------------------------------------------------ critique redesign (2026-10-12)

def _critique(payload, decision="NO_TRADE", context=None):
    from app.analysis.shadow_agents import CritiqueAgent
    base = {"candidate": "NO_TRADE", "bullish_score": 1, "bearish_score": 2,
            "conflicting_evidence": [], "source_health": {"may_signal": True}}
    base.update(payload)
    return CritiqueAgent().run(base, decision=decision, notes=[], context=context or {}).as_dict()


def test_critique_reports_on_no_trade_cycles_without_notes():
    out = _critique({"bullish_score": 1, "bearish_score": 9})
    assert out["status"] == "OK" and "No recent notes" not in out["summary"]
    assert any("lean strongly bearish" in r for r in out["reasons"])


def test_critique_names_the_risk_gate_and_near_misses():
    ctx = {"analyst": {"decision": "PUT_SETUP", "confidence": "MODERATE"},
           "risk": {"approved": False, "reward_risk": 1.27,
                    "reasons": ["reward/risk 1.27 below the minimum 1.50"]}}
    out = _critique({"candidate": "PUT_CANDIDATE"}, "SIGNAL_BLOCKED", ctx)
    text = " ".join(out["reasons"])
    assert "AI analyst agreed with the PUT candidate" in text
    assert "risk gate blocked: reward/risk 1.27 below the minimum 1.50" in text
    assert "near miss" in text and out["status"] == "OK"


def test_critique_reports_an_ai_veto():
    out = _critique({"candidate": "PUT_CANDIDATE"}, "SIGNAL_BLOCKED",
                    {"analyst": {"decision": "NO_TRADE"}, "risk": None})
    assert any("vetoed the PUT candidate" in r for r in out["reasons"])


def test_critique_warns_on_an_entry_against_conflicting_evidence():
    ctx = {"analyst": {"decision": "PUT_SETUP", "confidence": "MODERATE"},
           "risk": {"approved": True, "reward_risk": 1.6, "reasons": []}}
    out = _critique({"candidate": "PUT_CANDIDATE", "conflicting_evidence": ["a", "b", "c"]},
                    "BUY_PUT_ALERT", ctx)
    assert out["status"] == "WARNING" and "3 conflicting evidence items" in " ".join(out["reasons"])


def test_production_verdict_never_reaches_the_challenger_payload():
    """Critique gets the risk/AI verdict through context; the shared payload stays clean."""
    import inspect
    from app.analysis import shadow_agents
    source = inspect.getsource(shadow_agents.ShadowMaster.submit)
    assert 'payload["production_review"]' not in source and "risk_view" in source
