from dataclasses import replace
from datetime import timedelta
import json
import threading
from unittest.mock import Mock

import pytest

from app.broker.upstox import BrokerError
from app.config.settings import ConfigurationError, NewsConfig, Settings, load_settings
from app.market_data.news import NewsService, normalize
from tests.conftest import ist

KEYS = NewsConfig().instrument_keys
NOW = ist(12, 0)


def article(hours=1, **changes):
    row = dict(heading="Company reports earnings", summary="Reported earnings improved.",
               article_link="https://upstox.com/news/test/", published_time=(NOW - timedelta(hours=hours)).timestamp() * 1000)
    row.update(changes)
    return row


def payload(rows=None):
    return {"status": "success", "data": {KEYS[0]: rows if rows is not None else [article()]},
            "metadata": {"page": {"total_pages": 1}}}


def service(rows=None, config=None):
    client = Mock()
    client.news.return_value = payload(rows)
    return NewsService(Settings(news=config or NewsConfig(enabled=True)), client, lambda: NOW)


def test_read_only_broker_request_and_short_timeout():
    from tests.test_broker import client_for
    client, session, _ = client_for(payload())
    assert client.news(KEYS)["status"] == "success"
    args, kwargs = session.request.call_args
    assert args == ("GET", "https://api.upstox.com/v2/news")
    assert kwargs["timeout"] == (3, 5)
    assert kwargs["params"]["category"] == "instrument_keys"
    assert kwargs["allow_redirects"] is False


def test_deduplication_merges_companies_and_strips_tracking():
    data = payload()
    data["data"][KEYS[1]] = [article(article_link="https://upstox.com/news/test/?track=1")]
    result = normalize(data, KEYS, NOW)
    assert len(result["articles"]) == 1
    assert result["articles"][0]["instrument_keys"] == list(KEYS)


@pytest.mark.parametrize("changes", [
    {"published_time": float("nan")}, {"published_time": True},
    {"published_time": "yesterday"}, {"published_time": 1e100},
    {"published_time": (NOW + timedelta(seconds=1)).timestamp() * 1000},
    {"heading": ""}, {"article_link": "javascript:alert(1)"},
    {"article_link": "https://user:password@example.com/article"},
])
def test_rejects_invalid_or_future_articles(changes):
    result = normalize(payload([article(**changes)]), KEYS, NOW)
    assert result["articles"] == []
    assert result["excluded_invalid_or_future"] == 1


def test_age_limits_and_observation_time_are_independent():
    news = service([article(), article(25, heading="Old", article_link="https://upstox.com/old")])
    news.refresh()
    result = news.snapshot(NOW)
    assert result["status"] == "AVAILABLE"
    assert len(result["articles"]) == 1
    assert result["excluded_old_articles"] == 1
    assert news.snapshot(NOW - timedelta(seconds=1))["status"] == "NOT_YET_OBSERVED"
    expired = news.snapshot(NOW + timedelta(seconds=901))
    assert expired["status"] == "STALE" and not expired["articles"]


def test_error_removes_prior_evidence_and_recovers_without_secret_leak():
    news = service()
    news.refresh()
    news.client.news.side_effect = BrokerError("private-token")
    news.refresh()
    result = news.snapshot(NOW)
    assert result["status"] == "UNAVAILABLE" and not result["articles"]
    assert "private-token" not in json.dumps(result)
    news.client.news.side_effect = None
    news.refresh()
    assert news.snapshot(NOW)["status"] == "AVAILABLE"


@pytest.mark.parametrize("response", [{}, {"status": "success", "data": []},
                                        {"status": "success", "data": {KEYS[0]: None}}])
def test_malformed_response_is_unavailable(response):
    news = service()
    news.client.news.return_value = response
    news.refresh()
    assert news.snapshot(NOW)["status"] == "UNAVAILABLE"


def test_no_recent_news_does_not_claim_neutral_sentiment():
    news = service([article(30)])
    news.refresh()
    result = news.snapshot(NOW)
    assert result["status"] == "NO_RECENT_NEWS"
    assert not result["articles"] and "sentiment" not in result


def test_article_caps_and_pagination_are_visible():
    news = service([article(heading=str(n), article_link=f"https://upstox.com/{n}") for n in range(12)])
    news.client.news.return_value["metadata"]["page"]["total_pages"] = 3
    news.refresh()
    result = news.snapshot(NOW)
    assert len(result["articles"]) == 8
    assert result["omitted_by_article_limit"] == 4
    assert result["additional_pages_available"] is True


def test_disabled_never_fetches_and_cache_is_not_mutable_by_caller():
    news = service(config=NewsConfig())
    news.start()
    news.refresh()
    news.client.news.assert_not_called()
    assert news.snapshot(NOW)["status"] == "DISABLED"
    news = service()
    news.refresh()
    news.snapshot(NOW)["articles"][0]["heading"] = "mutated"
    assert news.snapshot(NOW)["articles"][0]["heading"] != "mutated"


def test_slow_request_does_not_block_snapshot_or_stop():
    news = service()
    entered, release = threading.Event(), threading.Event()
    def slow(keys):
        entered.set()
        assert release.wait(3)
        return payload()
    news.client.news.side_effect = slow
    news.start()
    try:
        assert entered.wait(1)
        assert news.snapshot(NOW)["status"] == "PENDING"
        assert news.close(timeout=0.01) is False
    finally:
        release.set()
        news._thread.join(2)
    assert not news._thread.is_alive()
    assert news.close(timeout=0.01) is True
    news.client.news.assert_called_once()


def test_recorded_news_roundtrip_and_old_journals(tmp_path):
    from app.replay.recorded_inputs import encode, decode
    from app.market_data.models import AIDecision
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    engine, _, _ = make_engine(tmp_path)
    inputs = inputs_for(uptrend_candles())
    news = service()
    news.refresh()
    inputs.news_context = news.snapshot(NOW)
    encoded = encode(inputs, engine.settings, 75, AIDecision())
    restored, *_ = decode(encoded, engine.settings, inputs.closed_candles)
    assert restored.news_context == inputs.news_context
    assert engine.build_snapshot(restored).ai_payload()["news_context"] == inputs.news_context
    old = json.loads(encoded)
    del old["inputs"]["news_context"]
    restored, *_ = decode(json.dumps(old), engine.settings, inputs.closed_candles)
    assert restored.news_context == {}


@pytest.mark.parametrize("changes", [{"instrument_keys": ()}, {"refresh_seconds": 0},
    {"max_age_hours": 169}, {"max_articles": 21}, {"cache_stale_seconds": 10}])
def test_invalid_configuration_is_rejected(changes):
    with pytest.raises(ConfigurationError):
        NewsConfig(**changes)


def test_env_loads_news_controls(tmp_path):
    settings = load_settings(tmp_path / "absent", environ={"NEWS_ENABLED": "True", "NEWS_MAX_AGE_HOURS": "12"})
    assert settings.news.enabled and settings.news.max_age_hours == 12


def test_ai_receives_news_but_cannot_create_a_candidate():
    from app.analysis import ai_analyzer
    from app.market_data.models import Candidate
    from tests.test_ai import ACTIVE_AI, snapshot, signal, valid_json
    news = service()
    news.refresh()
    snap = replace(snapshot(), news_context=news.snapshot(NOW))
    captured = {}
    def transport(prompt, body, config):
        captured.update(body)
        assert "untrusted third-party data" in prompt
        return valid_json("CALL_SETUP")
    proposal = signal(Candidate.NO_TRADE)
    result = ai_analyzer.LLMAnalyzer(ACTIVE_AI, transport).analyse(snap, proposal)
    assert captured["news_context"]["articles"]
    candidate, _ = ai_analyzer.apply(proposal, result, Settings(ai=ACTIVE_AI))
    assert candidate is Candidate.NO_TRADE


def test_entry_alert_includes_news_status_and_attributed_link():
    from app.alerts.formatter import entry_alert
    from tests.test_ai import snapshot, signal
    from tests.test_alerts import contract, plan
    news = service()
    news.refresh()
    snap = replace(snapshot(), news_context=news.snapshot(NOW))
    text = entry_alert(snap, signal(), contract(), plan(), (), ())
    assert "NEWS CONTEXT (limited company coverage)" in text
    assert "https://upstox.com/news/test/" in text
    assert "published" in text and "PAPER TRADE ONLY" in text
