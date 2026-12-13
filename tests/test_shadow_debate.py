from dataclasses import replace
from datetime import timedelta
import json
from copy import deepcopy

import pytest

from app.analysis.shadow_debate import ShadowDebate, conclusion, render
from app.analysis.shadow_agents import chart_payload
from app.config.settings import Settings, StorageConfig
from tests.test_ai import ACTIVE_AI, valid_json
from tests.conftest import ist

NOW = ist(12, 1)


def settings(tmp_path, **kwargs):
    return Settings(storage=StorageConfig(data_dir=str(tmp_path)), ai=ACTIVE_AI,
                    shadow_debate_enabled=True, **kwargs)


def payload():
    return {'timestamp': (NOW-timedelta(seconds=20)).isoformat(), 'candidate': 'NO_TRADE',
            'source_health': {'may_signal': True},
            'closed_candles_5m': [{'close': 22000}], 'spot': 22000}


def test_independent_then_one_rebuttal_each_without_mutating_input(tmp_path):
    seen = []
    def transport(prompt, body, config):
        seen.append(deepcopy(body))
        side = 'CALL' if 'CALL advocate' in prompt else 'PUT'
        assert config.timeout_seconds <= 10
        return valid_json(side+'_SETUP')
    data = payload()
    original = deepcopy(data)
    report = ShadowDebate(settings(tmp_path), transport, lambda: NOW).run(data)
    assert report['status'] == 'AVAILABLE' and report['actual_calls'] == 4
    assert data == original
    assert 'opponent_first_assessment' not in seen[0] and 'opponent_first_assessment' not in seen[1]
    assert seen[2]['opponent_first_assessment']['review']['decision'] == 'PUT_SETUP'
    assert seen[3]['opponent_first_assessment']['review']['decision'] == 'CALL_SETUP'
    assert report['master']['summary'] == 'CONFLICTING_CASES'
    assert report['master']['action'] == 'OBSERVE_ONLY'
    assert 'CALL: independent' in render(report)


def test_restart_preserves_interval_and_daily_reservations(tmp_path):
    calls = []
    def transport(*args):
        calls.append(1)
        return valid_json('NO_TRADE')
    conf = settings(tmp_path, shadow_debate_max_calls_per_day=4)
    ShadowDebate(conf, transport, lambda: NOW).run(payload())
    assert ShadowDebate(conf, transport, lambda: NOW).run(payload())['status'] == 'INTERVAL_LIMIT'
    report = ShadowDebate(conf, transport, lambda: NOW+timedelta(minutes=15)).run(payload(), recorded_test=True)
    assert report['status'] == 'DAILY_BUDGET_LIMIT' and len(calls) == 4


def test_provider_failure_is_safe_and_stops_rebuttals(tmp_path):
    def transport(*args):
        raise RuntimeError('private-token')
    report = ShadowDebate(settings(tmp_path), transport, lambda: NOW).run(payload())
    assert report['status'] == 'INCOMPLETE' and report['actual_calls'] == 2
    assert not report['rebuttal']
    assert 'private-token' not in json.dumps(report)


def test_wrong_side_output_rejected(tmp_path):
    report = ShadowDebate(settings(tmp_path), lambda *args: valid_json('PUT_SETUP'), lambda: NOW).run(payload())
    assert report['independent']['CALL']['status'] == 'INVALID_RESPONSE'
    assert report['master']['summary'] == 'INCOMPLETE'


@pytest.mark.parametrize('change,expected', [
    ({'timestamp': (NOW-timedelta(minutes=3)).isoformat()}, 'STALE_INPUT'),
    ({'timestamp': (NOW+timedelta(seconds=1)).isoformat()}, 'STALE_INPUT'),
    ({'source_health': {'may_signal': False}}, 'SOURCE_UNHEALTHY'),
    ({'closed_candles_5m': []}, 'CHART_DATA_MISSING'),
])
def test_bad_inputs_never_call_provider(tmp_path, change, expected):
    def transport(*args):
        pytest.fail('Should not call provider')
    report = ShadowDebate(settings(tmp_path), transport, lambda: NOW).run(dict(payload(), **change))
    assert report['status'] == expected


def test_disabled_and_no_trigger_never_spend(tmp_path):
    worker = ShadowDebate(replace(settings(tmp_path), shadow_debate_enabled=False), clock=lambda: NOW)
    assert worker.run(payload())['status'] == 'DISABLED'
    assert ShadowDebate(settings(tmp_path), clock=lambda: NOW).run(payload(), triggered=False)['status'] == 'NO_TRIGGER'


def test_chart_export_excludes_forming_and_future_candles(make_candle):
    bar = make_candle(15, 10, 12, 9, 11)
    future = replace(bar, start=NOW)
    forming = replace(bar, closed=False)
    assert len(chart_payload([bar, future, forming], NOW)) == 1


def test_chart_export_omits_index_zero_volume_but_keeps_traded_volume(make_candle):
    bar = make_candle(15, 10, 12, 9, 11)
    assert "volume" not in chart_payload([replace(bar, volume=0)], NOW)[0]
    assert chart_payload([replace(bar, volume=1500)], NOW)[0]["volume"] == 1500


def test_master_summary_requires_complete_reviews():
    call = {'status': 'AVAILABLE', 'review': {'decision': 'CALL_SETUP'}}
    none = {'status': 'AVAILABLE', 'review': {'decision': 'NO_TRADE'}}
    assert conclusion(call, none) == 'CALL_CASE_ONLY'
    assert conclusion(none, none) == 'BOTH_ABSTAIN'
    assert conclusion(call, {}) == 'INCOMPLETE'
