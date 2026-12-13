"""Official free feeds (RBI, SEBI, PIB, Fed, White House, ECB) and their shadow
impact labels, owner request 2026-10-27. Synthetic feeds and a fake labeller: no
network, no OpenAI call."""
from datetime import datetime, timedelta
import json
from pathlib import Path

import pytest

from intel.config import load_config
from intel.sources import market_news, official_impact
from intel.sources.official_feeds import OfficialFeedsSource, validate_feed
from intel.sources.public_feeds import PublicFeedsSource, parse_feed
from intel.store import IntelStore, make_record
from app.utils.time_utils import IST

NOW = datetime(2026, 10, 27, 10, 0, tzinfo=IST)
CONFIG = Path(__file__).resolve().parents[1] / "intel" / "intel_config_news.json"


def rss(*items):
    body = "".join(f"<item><title>{t}</title><link>{l}</link>{f'<pubDate>{d}</pubDate>' if d else ''}</item>"
                   for t, l, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()


def feed(**overrides):
    base = {"id": "rbi_press", "institution": "Reserve Bank of India", "category": "central_bank",
            "region": "IN", "url": "https://rbi.org.in/pressreleases_rss.xml"}
    return dict(base, **overrides)


# ------------------------------------------------------------------ allowlist
def test_configured_feeds_validate_and_only_official_hosts_are_allowed():
    config = load_config(CONFIG)
    feeds = config.sources["official_feeds"].options["feeds"]
    assert len(feeds) == 9 and all(validate_feed(f)["platform"] == "official" for f in feeds)
    for bad in (feed(url="http://rbi.org.in/pressreleases_rss.xml"),            # not HTTPS
                feed(url="https://evil.example/pressreleases_rss.xml"),          # host not allowlisted
                feed(url="https://rbi.org.in/anything.xml"),                     # path not allowlisted
                feed(url="https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=2&Regid=3&reg=48"),   # Hindi redirect target
                feed(url="https://www.sebi.gov.in/sebirss.xml?x=1"),            # query not allowed
                feed(category="news"), feed(region="UK"), dict(feed(), extra="x")):
        with pytest.raises(ValueError):
            validate_feed(bad)
    with pytest.raises(ValueError):                                         # public feeds keep their own allowlist
        PublicFeedsSource([{"id": "x", "platform": "news", "publisher": "RBI",
                            "url": "https://rbi.org.in/pressreleases_rss.xml"}])


# ------------------------------------------------------------- official records
def test_official_records_carry_institution_and_honest_times():
    body = rss(("Monetary Policy Statement &amp;#2327; Governor", "https://rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=1", None),
               ("Fed holds rates", "https://www.federalreserve.gov/newsevents/pressreleases/x.htm",
                "Mon, 26 Oct 2026 18:00:00 GMT"),
               ("From the future", "https://www.federalreserve.gov/newsevents/y.htm", "Mon, 26 Oct 2099 18:00:00 GMT"))
    source = OfficialFeedsSource([feed()], transport=lambda url: body)
    source.gate.arm()                                                       # the collector reserves one request
    records = source.poll(NOW)
    items = [r for r in records if r["payload"].get("headline")]
    assert {r["source"] for r in records} == {"official_feeds"}
    assert len(items) == 2                                                  # future item excluded
    undated = next(r for r in items if r["payload"]["published_at"] is None)
    assert undated["payload"]["headline"] == "Monetary Policy Statement ग Governor"   # entity decoded
    assert undated["payload"]["institution"] == "Reserve Bank of India"
    assert undated["payload"]["category"] == "central_bank" and undated["payload"]["region"] == "IN"
    assert "PUBLICATION_TIME_UNKNOWN" in undated["quality_flags"]
    assert undated["available_at"] == NOW.isoformat()                       # first observation, never guessed


def test_public_feed_records_are_unchanged_by_the_refactor():
    body = rss(("Markets &amp;#2327; rally", "https://www.thehindu.com/business/a", "Mon, 26 Oct 2026 18:00:00 GMT"))
    pub = {"id": "the_hindu", "platform": "news", "publisher": "The Hindu",
           "url": "https://www.thehindu.com/feeder/default.rss"}
    (item, poll), _ = parse_feed(body, pub, NOW)
    assert item["source"] == "public_news_feeds" and poll["source"] == "public_news_feeds"
    assert set(item["payload"]) == {"feed_id", "platform", "publisher", "headline", "url", "published_at",
                                    "content_policy"}
    assert item["payload"]["headline"] == "Markets &#2327; rally"           # not unescaped (as before)


# ------------------------------------------------------------- impact labels
class FakeLabeller:
    def __init__(self):
        self.sent = []

    def __call__(self, body):
        items = json.loads(body["messages"][1]["content"])["items"]
        self.sent.append([i["headline"] for i in items])
        return {"choices": [{"message": {"content": json.dumps({"items": [
            {"id": i["id"], "scope": "MARKET_WIDE", "theme": "RBI_POLICY", "nifty_impact": "NEUTRAL",
             "importance": "MEDIUM", "event_key": "x", "rationale": "y"} for i in items]})}}]}


def store_official(store, feed_id, headline, url, when=NOW - timedelta(minutes=5)):
    record = make_record("official_feeds", f"{feed_id}|{headline}",
                         {"feed_id": feed_id, "platform": "official", "publisher": feed_id, "headline": headline,
                          "url": url, "published_at": None, "institution": feed_id, "category": "regulator",
                          "region": "IN", "content_policy": "HEADLINE_AND_LINK_ONLY"},
                         observed_at=when, collected_at=when, available_at=when, collection_mode="LIVE",
                         quality_flags=["PUBLICATION_TIME_UNKNOWN"])
    store.append(record, now=when)


def test_official_impact_labels_in_its_own_store_with_auditable_rules(tmp_path):
    store = IntelStore(tmp_path)
    store_official(store, "sebi", "SEBI Order for Compliance - Recovery Certificate 8484",
                   "https://www.sebi.gov.in/enforcement/recovery-proceedings/oct-2026/x.html")
    store_official(store, "sebi", "Circular on margin framework for index derivatives",
                   "https://www.sebi.gov.in/legal/circulars/oct-2026/y.html")
    store_official(store, "pib_press", "Governor of Telangana meets the Prime Minister",
                   "https://www.pib.gov.in/PressReleasePage.aspx?PRID=1")
    store_official(store, "pib_press", "Finance Minister announces GST rate cut on essentials",
                   "https://www.pib.gov.in/PressReleasePage.aspx?PRID=2")
    store_official(store, "rbi_press", "Money Market Operations as on October 26, 2026",
                   "https://rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=3")
    labeller = FakeLabeller()
    source = official_impact.OfficialImpactSource(store, labeller, {})
    records = source.poll(NOW)
    assert {r["source"] for r in records} == {"official_impact"}
    assert sorted(labeller.sent[0]) == ["Circular on margin framework for index derivatives",
                                        "Finance Minister announces GST rate cut on essentials",
                                        "Money Market Operations as on October 26, 2026"]
    ruled = {r["payload"]["headline"]: r for r in records if r["payload"]["model"] == "rule"}
    assert set(ruled) == {"SEBI Order for Compliance - Recovery Certificate 8484",
                          "Governor of Telangana meets the Prime Minister"}
    assert all(r["payload"]["prompt_version"] == official_impact.RULE_VERSION for r in ruled.values())
    assert all(r["payload"]["prompt_version"] == market_news.PROMPT_VERSION       # same prompt as market_news
               for r in records if r["payload"]["model"] != "rule")
    for r in records:
        store.append(r, now=NOW)
    assert source.pending(NOW + timedelta(minutes=1)) == []                 # nothing labelled twice
    # market_news never reads official releases (frozen brief lean and alerts unchanged)
    assert market_news.MarketNewsSource(store, labeller, {}).pending(NOW) == []
    assert not list(store.files("market_news"))


def test_official_labels_do_not_reach_the_morning_brief_lean(tmp_path):
    from app.reports import morning_brief
    store = IntelStore(tmp_path)
    store.append(make_record("official_impact", "o1", {
        "article_id": "official_feeds:o1", "article_revision": "r", "headline": "RBI cuts repo rate",
        "publisher": "Reserve Bank of India", "published_at": (NOW - timedelta(hours=2)).isoformat(),
        "scope": "MARKET_WIDE", "theme": "RBI_POLICY", "nifty_impact": "POSITIVE", "importance": "HIGH",
        "event_key": "rbi repo cut", "rationale": "x", "model": "m", "prompt_version": "p"},
        observed_at=NOW - timedelta(hours=1), collected_at=NOW - timedelta(hours=1),
        available_at=NOW - timedelta(hours=1), collection_mode="DERIVED"), now=NOW - timedelta(hours=1))
    news = morning_brief.news_section(tmp_path, NOW - timedelta(hours=18), NOW)
    assert not news.get("events") and news.get("score") is None


# ------------------------------------------------------------- lineage
def test_lineage_shows_official_feeds_feeding_their_own_labels():
    import scripts.agent_dashboard as dash
    from app.config.settings import load_settings
    sources = [{"name": n, "label": dash.SOURCE_LABELS[n], "state": "OK"}
               for n in ("official_feeds", "official_impact", "market_news", "public_news_feeds")]
    graph = dash.lineage(load_settings(), {"session": {"state": "CLOSED"}, "agents": []},
                         {"collector": {"state": "RUNNING"}, "sources": sources})
    edges = graph["intel"]["edges"]
    assert any(e["from"] == "src:official_feeds" and e["to"] == "src:official_impact" for e in edges)
    assert not any(e["from"] == "src:official_feeds" and e["to"] in ("src:market_news", "shadow_export")
                   for e in edges)
