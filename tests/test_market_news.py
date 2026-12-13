"""Market-impact news labels (index-level). Fixture transport only; no paid call is made here."""

import json
from datetime import timedelta

from intel.collector import NETWORK_SOURCES
from intel.sources import market_news as mn
from intel.store import IntelStore
from intel.upstox_read import ReadError
from tests.test_news_sentiment import NOW, article, seed_news


class FakeLLM:
    def __init__(self, mode="ok"):
        self.bodies, self.mode = [], mode

    def __call__(self, body):
        self.bodies.append(body)
        if self.mode == "http":
            raise ReadError("HTTP_500")
        items = json.loads(body["messages"][1]["content"])["items"]
        out = [{"id": i["id"], "scope": "MARKET_WIDE", "theme": "RBI_POLICY", "nifty_impact": "POSITIVE",
                "importance": "HIGH", "event_key": "RBI Cuts Repo Rate", "rationale": "Easier policy."}
               for i in items]
        if self.mode == "bad_enum":
            out[0]["scope"] = "GLOBAL"
        return {"choices": [{"message": {"content": json.dumps({"items": out})}}]}


def source(store, llm, **options):
    return mn.MarketNewsSource(store, llm, options, clock=lambda: NOW)


def test_labels_are_point_in_time_and_carry_the_headline(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("RBI cuts repo rate", NOW - timedelta(hours=3)))
    (r,) = source(store, FakeLLM()).poll(NOW)
    assert r["status"] == "OK" and r["collection_mode"] == "DERIVED"
    assert r["available_at"] == NOW.isoformat()
    p = r["payload"]
    assert p["scope"] == "MARKET_WIDE" and p["nifty_impact"] == "POSITIVE" and p["event_key"] == "rbi cuts repo rate"
    assert p["headline"] == "RBI cuts repo rate" and p["prompt_version"] == mn.PROMPT_VERSION
    assert "LLM_LABEL_UNVALIDATED" in r["quality_flags"]


def test_labelled_items_are_not_sent_again_and_old_items_are_skipped(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("Fresh story", NOW - timedelta(hours=2)),
              article("Ancient story", NOW - timedelta(days=5)))
    src, llm = source(store, FakeLLM()), FakeLLM()
    src.transport = llm
    records = src.poll(NOW)
    assert [r["payload"]["headline"] for r in records] == ["Fresh story"]
    for r in records:
        store.append(r, now=NOW)
    assert src.poll(NOW) == [] and len(llm.bodies) == 1


def test_invalid_response_is_stored_invalid_and_network_failure_stays_pending(tmp_path):
    store = IntelStore(tmp_path)
    seed_news(store, article("Story", NOW - timedelta(hours=1)))
    (bad,) = source(store, FakeLLM("bad_enum")).poll(NOW)
    assert bad["status"] == "INVALID" and bad["payload"]["scope"] is None
    try:
        source(store, FakeLLM("http")).poll(NOW)
        raised = False
    except ReadError:
        raised = True
    assert raised and source(store, FakeLLM()).has_pending(NOW)


def test_market_news_is_a_registered_network_source():
    assert "market_news" in NETWORK_SOURCES


def _feed(store, rid, url, headline, feed="the_hindu"):
    from intel.store import make_record
    store.append(make_record("public_news_feeds", rid, {"feed_id": feed, "url": url, "headline": headline,
                                                        "publisher": "The Hindu"},
                             observed_at=NOW - timedelta(hours=1), collected_at=NOW - timedelta(hours=1),
                             source_time=NOW - timedelta(hours=1)), now=NOW - timedelta(hours=1))


def test_denied_feed_sections_get_an_explicit_rule_record_and_are_never_paid_for(tmp_path):
    """News quality 2026-10-21: sport/entertainment/... from The Hindu skip the LLM, visibly."""
    from intel.sources import news_sentiment as ns, relevance_rule as rr
    store = IntelStore(tmp_path)
    _feed(store, "s1", "https://www.thehindu.com/sport/cricket/a-match/article1.ece", "Cricket final")
    _feed(store, "m1", "https://www.thehindu.com/business/markets/sensex-up/article2.ece", "Sensex rises")
    _feed(store, "o1", "https://example.org/sport/x", "Other feed sport", feed="business_standard")
    llm = FakeLLM()
    records = source(store, llm).poll(NOW)
    by = {r["payload"]["headline"]: r for r in records}
    rule = by["Cricket final"]
    assert rule["payload"]["model"] == rr.RULE_MODEL and rule["payload"]["scope"] == "NOT_MARKET"
    assert rule["payload"]["nifty_impact"] is None and "RULE_LABEL" in rule["quality_flags"]
    assert rule["provenance"]["method"] == "url_section_rule"
    sent = json.loads(llm.bodies[0]["messages"][1]["content"])["items"]
    assert {i["headline"] for i in sent} == {"Sensex rises", "Other feed sport"}   # only the Hindu rule applies
    for r in records:
        store.append(r, now=NOW)
    assert not source(store, FakeLLM()).has_pending(NOW)              # rule records count as done
    assert len(list(store.read("public_news_feeds", NOW.date().isoformat()))) == 3   # raw items kept

    class NoCall:
        def __call__(self, body):
            raise AssertionError("no request for rule-only batches")
    store2 = IntelStore(tmp_path / "b")
    _feed(store2, "s2", "https://www.thehindu.com/entertainment/movies/x/article3.ece", "Film review")
    (only,) = ns.NewsSentimentSource(store2, NoCall(), {}).poll(NOW)
    assert only["payload"]["relevance"] == "NOT_ABOUT_COMPANY" and only["payload"]["sentiment"] is None
    assert only["payload"]["prompt_version"] == rr.RULE_VERSION


def test_economic_headline_in_a_denied_section_escapes_to_the_llm(tmp_path):
    """CM09 (url-section-v2): the section alone never hides an economy/market/policy story;
    excluded items are UNASSESSED by the rule, not judged LOW."""
    from intel.sources import relevance_rule as rr
    store = IntelStore(tmp_path)
    _feed(store, "e1", "https://www.thehindu.com/education/rbi-cuts-repo-rate/article9.ece",
          "RBI cuts repo rate by 50 bps")
    _feed(store, "e2", "https://www.thehindu.com/sport/football/x/article10.ece", "League final tonight")
    llm = FakeLLM()
    records = source(store, llm).poll(NOW)
    sent = json.loads(llm.bodies[0]["messages"][1]["content"])["items"]
    assert {i["headline"] for i in sent} == {"RBI cuts repo rate by 50 bps"}
    (rule,) = [r for r in records if r["payload"]["model"] == rr.RULE_MODEL]
    assert rule["payload"]["headline"] == "League final tonight"
    assert rule["payload"]["importance"] is None and rule["payload"]["assessment"] == rr.ASSESSMENT
    assert "RULE_EXCLUDED_UNASSESSED" in rule["quality_flags"]
    for words in ("Sensex", "GST council", "bank loans", "crude oil prices", "tariffs"):
        assert rr.escapes({"payload": {"headline": f"News about {words}"}}), words
    assert not rr.escapes({"payload": {"headline": "Cricket: India win the toss"}})