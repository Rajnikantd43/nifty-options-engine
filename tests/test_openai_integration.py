"""OpenAI integration tests with no network or real configuration writes."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from app.analysis import ai_analyzer, ai_setup
from app.config.settings import AIConfig, Settings


def test_transport_requests_strict_schema_and_disables_retries(monkeypatch):
    create = Mock(return_value=SimpleNamespace(choices=[
        SimpleNamespace(message=SimpleNamespace(content='{}'))]))
    client = Mock(return_value=SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create))))
    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=client))
    ai_analyzer._openai_transport('review', {}, AIConfig(model='gpt-4.1-mini'))
    assert client.call_args.kwargs['max_retries'] == 0
    args = create.call_args.kwargs
    assert args['max_completion_tokens'] == 900
    schema = args['response_format']['json_schema']
    assert schema['strict'] is True
    assert schema['schema']['additionalProperties'] is False
    assert set(schema['schema']['required']) == set(schema['schema']['properties'])


def test_setup_does_not_claim_success_when_openai_rejects_key():
    settings = Settings(ai=AIConfig(enabled=True, provider='openai', openai_api_key='fake'))
    report = ai_setup.run(settings, verify=lambda *_: (False, 'AuthenticationError'))
    assert not report.ok
    assert 'OpenAI verification call failed' in report.problems


def test_setup_enables_openai_only_after_successful_verification():
    settings = Settings(ai=AIConfig(provider='openai', openai_api_key='fake'))
    writes = []
    active = settings.with_overrides(ai=AIConfig(enabled=True, provider='openai', openai_api_key='fake'))
    report = ai_setup.run(settings, verify=lambda *_: (True, 'verified'),
                          env_writer=lambda *args: writes.append(args), loader=lambda: active)
    assert report.ok
    assert writes == [('AI_ENABLED', 'True')]


def test_verify_rejects_schema_valid_setup_during_connectivity_test(monkeypatch):
    payload = dict(decision='PUT_SETUP', confidence='HIGH', supporting_reasons=[],
                   conflicting_reasons=[], risk_flags=[], invalidation_conditions=[])
    monkeypatch.setattr(ai_analyzer, '_openai_transport', lambda *_: json.dumps(payload))
    ok, _ = ai_setup.verify_openai('fake', 'gpt-4.1-mini')
    assert not ok
