"""Shadow news-sentiment labels. Fixture transport only; no paid call is made here."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from intel import config as intel_config
from intel.collector import Collector, build_sources
from intel.config import IntelConfig, SourceConfig
from intel.features import build_pre_open
from intel.sources import news_sentiment as ns, news_upstox
from intel.store import IntelStore
from intel.upstox_read import ReadError
from tests.test_intel_phase2 import UNIVERSE, KA, KB, armed, article, fake_client, ist, news_payload

ROOT = Path(__file__).resolve().parents[1]
NOW = ist(2026, 10, 12, 20)


def seed_news(store, *stories, when=NOW - timedelta(hours=1)):
    client, _ = fake_client((200, news_payload(**{KA: list(stories), KB: []})))
    armed(client)
    for r in news_upstox.NewsUpstoxSource(client, UNIVERSE, {"batch_size": 2}).poll(when):
        store.append(r, now=when)


class FakeLLM:
    def __init__(self, *, mode="ok"):
        self.bodies, self.mode = [], mode

    def __call__(self, body):
        self.bodies.append(body)
        if self.mode == "http":
            raise ReadError("HTTP_500")
        items = json.loads(body["messages"][1]["content"])["items"]
        out = [{"id": i["id"], "sentiment": "POSITIVE", "materiality": "HIGH",
                "relevance": "DIRECT", "rationale": "Large order win."} for i in items]
        if self.mode == "bad_enum":
            out[0]["sentiment"] = "BULLISH"
        if self.mode == "missing_id":
            out = out[1:]
        return {"choices": [{"message": {"content": json.dumps({"items": out})}}]}


def source(store, llm, **options):
    return ns.NewsSentimentSource(store, llm, options, {KA: "AAA", KB: "BBB"}, clock=lambda: NOW)


def test_labels_are_derived_point_in_time_records(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("Order win", NOW - timedelta(hours=3)))
    llm = FakeLLM()
    records = source(store, llm).poll(NOW)
    (r,) = records
    assert r["status"] == "OK" and r["collection_mode"] == "DERIVED" and r["pit_eligible"]
    assert r["available_at"] == NOW.isoformat()                    # when labelled, not when published
    assert datetime.fromisoformat(r["source_time"]) == NOW - timedelta(hours=3)   # publication instant
    assert r["payload"]["sentiment"] == "POSITIVE" and r["payload"]["companies"] == [KA]
    body = llm.bodies[0]
    assert body["temperature"] == 0 and body["response_format"]["json_schema"]["strict"] is True
    assert "untrusted" in body["messages"][0]["content"]
    assert json.loads(body["messages"][1]["content"])["items"][0]["company"] == "AAA"


def test_labelled_articles_are_not_sent_again_and_revisions_are(tmp_path):
    store = IntelStore(tmp_path)
    story = article("Order win", NOW - timedelta(hours=3))
    seed_news(store, story)
    llm = FakeLLM()
    for r in source(store, llm).poll(NOW):
        store.append(r, now=NOW)
    assert source(store, llm).poll(NOW + timedelta(minutes=10)) == []
    seed_news(store, dict(story, heading="Order win (revised)"), when=NOW + timedelta(minutes=20))
    again = source(store, llm).poll(NOW + timedelta(minutes=30))
    assert len(again) == 1 and len(llm.bodies) == 2                 # only the new revision


@pytest.mark.parametrize("mode", ["bad_enum", "missing_id"])
def test_invalid_output_is_stored_invalid_and_never_resent(tmp_path, mode):
    store = IntelStore(tmp_path)
    seed_news(store, article("A", NOW - timedelta(hours=2), "https://x.com/a"),
              article("B", NOW - timedelta(hours=2), "https://x.com/b"))
    llm = FakeLLM(mode=mode)
    records = source(store, llm).poll(NOW)
    assert {r["status"] for r in records} == {"INVALID"} and len(records) == 2
    assert all(r["payload"]["sentiment"] is None and not r["pit_eligible"] for r in records)
    for r in records:
        store.append(r, now=NOW)
    assert source(store, llm).poll(NOW + timedelta(minutes=10)) == []
    assert len(llm.bodies) == 1


def test_http_failure_leaves_articles_pending(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("A", NOW - timedelta(hours=2)))
    with pytest.raises(ReadError):
        source(store, FakeLLM(mode="http")).poll(NOW)
    assert len(source(store, FakeLLM()).poll(NOW)) == 1


def test_batches_are_bounded(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, *[article(f"S{i}", NOW - timedelta(hours=2), f"https://x.com/{i}") for i in range(7)])
    llm = FakeLLM()
    assert len(source(store, llm, batch_size=3).poll(NOW)) == 3
    with pytest.raises(ValueError):
        source(store, llm, batch_size=50)


def test_collector_runs_sentiment_under_its_own_budget(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("A", NOW - timedelta(hours=2)))
    llm = FakeLLM()
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={"news_sentiment": SourceConfig(
        name="news_sentiment", enabled=True, network=True, interval_seconds=600, max_calls_per_day=2,
        min_call_spacing_seconds=60, options={"_transport": llm})})
    collector = Collector(cfg, build_sources(cfg), clock=lambda: NOW, sleeper=lambda s: None)
    collector.run_once()
    assert collector.stats["written"] == 1
    assert json.loads((tmp_path / "_budget" / "news_sentiment.json").read_text())["calls"] == 1


def test_features_count_labels_but_never_treat_unlabelled_as_neutral(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("A", NOW - timedelta(hours=2), "https://x.com/a"),
              article("B", NOW - timedelta(hours=2), "https://x.com/b"))
    agent = source(store, FakeLLM(), batch_size=1)
    agent.clock = lambda: NOW - timedelta(minutes=30)
    for r in agent.poll(NOW - timedelta(minutes=30)):
        store.append(r, now=NOW - timedelta(minutes=30))
    labels = build_pre_open(store, NOW, NOW)["payload"]["features"]["news_24h"]["value"]["sentiment_labels"]
    assert labels["labelled"] == 1 and labels["unlabelled"] == 1
    assert labels["by_sentiment"] == {"POSITIVE": 1} and "NEUTRAL" not in labels["by_sentiment"]


def test_shipped_config_keeps_sentiment_off_until_news_is_validated():
    cfg = intel_config.load_config()
    # Cap raised 60 -> 120 on 2026-10-12 (public feeds are labelled too); still bounded.
    assert cfg.sources["news_sentiment"].enabled is False and cfg.sources["news_sentiment"].max_calls_per_day <= 120


def test_only_the_shadow_bridge_reads_intel():
    """Since 2026-10-12 the shadow debate/challenger receive news context through
    app/analysis/intel_context.py. Nothing else in app/ may import intel, and only
    the shadow master may import the bridge: production analysis, risk and S3 stay isolated."""
    import ast

    def imports(path):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                yield from (a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                yield node.module

    reads_intel, reads_bridge = set(), set()
    for path in (ROOT / "app").rglob("*.py"):
        names = set(imports(path))
        rel = path.relative_to(ROOT).as_posix()
        if any(n == "intel" or n.startswith("intel.") for n in names):
            reads_intel.add(rel)
        if "app.analysis.intel_context" in names:
            reads_bridge.add(rel)
    assert reads_intel <= {"app/analysis/intel_context.py"}
    assert reads_bridge <= {"app/analysis/shadow_agents.py"}


def test_completion_time_is_after_transport(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("Order win", NOW - timedelta(hours=3)))
    done = NOW + timedelta(seconds=25)
    agent = ns.NewsSentimentSource(store, FakeLLM(), clock=lambda: done)
    assert agent.poll(NOW)[0]['available_at'] == done.isoformat()


def test_public_feed_labels_preserve_source_and_deduplicate(tmp_path):
    from intel.store import make_record
    store = IntelStore(tmp_path)
    row = make_record('public_news_feeds', 'story1', {'headline':'Company wins order', 'summary':''},
                      observed_at=NOW, collected_at=NOW, source_time=NOW)
    store.append(row, now=NOW)
    agent = source(store, FakeLLM())
    result = agent.poll(NOW)[0]
    assert result['payload']['article_source'] == 'public_news_feeds'
    assert result['provenance']['inputs'][0][1] == 'story1'
    store.append(result, now=NOW)
    assert not agent.has_pending(NOW)
