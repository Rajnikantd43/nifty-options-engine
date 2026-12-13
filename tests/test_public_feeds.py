from datetime import datetime, timedelta, timezone
import json
import xml.etree.ElementTree as ET

import pytest

from app.utils.time_utils import IST
from intel.collector import Collector, build_sources
from intel.config import IntelConfig, SourceConfig, load_config
from intel.sources.public_feeds import (
    FeedError, PublicFeedsSource, _child_text, parse_feed, validate_feed,
)
from intel.upstox_read import GateClosed
from intel.store import IntelStore


NOW = datetime(2026, 10, 12, 2, 15, tzinfo=IST)
RSS_FEED = {"id": "business_standard", "platform": "news", "publisher": "Business Standard",
            "url": "https://www.business-standard.com/rss/home_page_top_stories.rss"}
ATOM_FEED = {"id": "reddit_india_investments", "platform": "reddit",
             "publisher": "Reddit r/IndiaInvestments",
             "url": "https://www.reddit.com/r/IndiaInvestments/new/.rss"}


def test_rss_parser_stores_bounded_headline_and_source_metadata_only():
    body = b"""<rss version='2.0'><channel><item><title>Market headline</title>
      <link>https://www.business-standard.com/markets/story</link>
      <guid>story-1</guid><pubDate>Mon, 12 Oct 2026 02:00:00 +0530</pubDate>
      <description>Long copyrighted body should not be retained</description></item></channel></rss>"""

    records, counts = parse_feed(body, RSS_FEED, NOW)

    article, poll = records
    assert article["payload"]["headline"] == "Market headline"
    assert article["payload"]["published_at"] == "2026-10-11T20:30:00+00:00"
    assert "description" not in article["payload"]
    assert article["source_time"] == "2026-10-11T20:30:00+00:00"
    assert poll["payload"]["feed_id"] == "business_standard"
    assert counts == {"items_seen": 1, "items_stored": 1, "items_rejected": 0}


def test_atom_parser_uses_alternate_link_and_ignores_user_content():
    body = b"""<feed xmlns='http://www.w3.org/2005/Atom'><entry>
      <id>post-1</id><title>Community post title</title>
      <link rel='alternate' href='https://www.reddit.com/r/IndiaInvestments/comments/1/post/'/>
    <published>2026-10-11T20:00:00Z</published><content>private-to-this-record</content>
      </entry></feed>"""

    records, _ = parse_feed(body, ATOM_FEED, NOW)

    assert records[0]["payload"]["platform"] == "reddit"
    assert records[0]["payload"]["url"].startswith("https://www.reddit.com/")
    assert "content" not in records[0]["payload"]


def test_parser_excludes_future_and_unsafe_article_links():
    body = b"""<rss><channel>
      <item><title>Future</title><link>https://news.example/future</link>
      <pubDate>Tue, 13 Oct 2026 00:00:00 +0000</pubDate></item>
      <item><title>Unsafe link</title><link>javascript:alert(1)</link>
      <pubDate>Mon, 12 Oct 2026 01:00:00 +0000</pubDate></item>
      <item><title>No timezone</title><link>https://news.example/no-time</link>
      <pubDate>12 Oct 2026</pubDate></item>
    </channel></rss>"""

    records, counts = parse_feed(body, RSS_FEED, NOW)

    assert len(records) == 2  # one article and its poll receipt
    assert records[0]["payload"]["headline"] == "No timezone"
    assert records[0]["source_time"] is None
    assert records[0]["quality_flags"] == ["PUBLICATION_TIME_UNKNOWN"]
    assert counts == {"items_seen": 3, "items_stored": 1, "items_rejected": 1}
    assert records[-1]["payload"]["future_items_excluded"] == 1


@pytest.mark.parametrize("url", [
    "http://www.thehindu.com/feeder/default.rss",
    "https://evil.example/feed.xml",
    "https://www.thehindu.com/feeder/default.rss?url=https://evil.example",
    "https://www.reddit.com/r/IndiaInvestments/comments/.rss",
    "https://www.youtube.com/feeds/videos.xml?channel_id=bad",
    "https://user:pass@www.reddit.com/r/IndiaInvestments/new/.rss",
])
def test_feed_urls_must_match_the_https_host_and_path_allowlist(url):
    with pytest.raises(ValueError):
        validate_feed({**RSS_FEED, "url": url})


def test_xml_dtd_is_refused():
    with pytest.raises(FeedError, match="DTD"):
        parse_feed(b"<!DOCTYPE rss [<!ENTITY x 'x'>]><rss/>", RSS_FEED, NOW)


def test_feed_titles_cannot_inject_terminal_control_sequences():
        item = ET.Element("item")
        title = ET.SubElement(item, "title")
        title.text = "Headline \x1b[2Jclean"

        assert _child_text(item, "title") == "Headline [2Jclean"


def test_one_shot_gate_and_feed_rotation():
    requested = []
    feeds = [RSS_FEED, ATOM_FEED]
    source = PublicFeedsSource(feeds, transport=lambda url: requested.append(url) or b"<rss><channel/></rss>")
    with pytest.raises(GateClosed):
        source.poll(NOW)
    source.gate.arm()
    source.poll(NOW)
    with pytest.raises(GateClosed):
        source.poll(NOW + timedelta(minutes=5))
    source.gate.arm()
    source.poll(NOW + timedelta(minutes=5))
    assert requested == [RSS_FEED["url"], ATOM_FEED["url"]]


def test_shipped_multisource_config_uses_only_public_feed_adapter():
    config = load_config("intel/intel_config_multisource.json")
    assert config.enabled
    assert set(config.sources) == {"calendar", "public_news_feeds"}
    feed_config = config.sources["public_news_feeds"]
    assert feed_config.interval_seconds == 300
    assert feed_config.max_calls_per_day == 300
    assert len(feed_config.options["feeds"]) == 4
    assert {feed["platform"] for feed in feed_config.options["feeds"]} == {"news", "reddit", "youtube"}

    sources = build_sources(config, client_factory=lambda _: pytest.fail("unexpected Upstox client"))

    assert [source.name for source in sources] == ["calendar", "public_news_feeds"]
    assert isinstance(sources[1], PublicFeedsSource)


def test_collector_records_feed_identity_in_heartbeat_and_reserves_one_request(tmp_path):
    source_config = SourceConfig(name="public_news_feeds", enabled=True, network=True,
                                interval_seconds=10, max_calls_per_day=4,
                                min_call_spacing_seconds=1,
                                options={"feeds": [RSS_FEED]})
    config = IntelConfig(enabled=True, data_dir=tmp_path,
                         sources={"public_news_feeds": source_config})
    source = PublicFeedsSource([RSS_FEED], transport=lambda _: b"<rss><channel/></rss>")
    collector = Collector(config, [source], clock=lambda: NOW, sleeper=lambda _: None)

    collector.run_once()

    status = collector.source_status["public_news_feeds"]
    assert status["state"] == "OK" and status["feed_id"] == "business_standard"
    assert status["items_stored"] == 0
    assert status["next_poll_at"] == (NOW + timedelta(seconds=10)).isoformat()
    budget = json.loads((tmp_path / "_budget" / "public_news_feeds.json").read_text())
    assert budget["calls"] == 1
    assert len(list(IntelStore(tmp_path).read("public_news_feeds"))) == 1  # poll receipt

def test_one_failing_feed_is_isolated_and_cooled_down():
    """2026-10-12: YouTube failed 16/34 polls and backed off the whole source."""
    ok_body = b'<rss><channel><item><title>Headline</title><link>https://x.com/a</link></item></channel></rss>'

    def transport(url):
        if "reddit" in url:
            raise FeedError("HTTP_404")
        return ok_body

    source = PublicFeedsSource([RSS_FEED, ATOM_FEED], transport=transport)
    source.gate.arm()
    assert source.poll(NOW)[-1]["status"] == "OK"                     # business standard
    source.gate.arm()
    failed = source.poll(NOW)                                          # reddit fails: no raise
    assert failed[0]["status"] == "UNAVAILABLE" and failed[0]["payload"]["error_kind"] == "HTTP_404"
    for minutes in (1, 2, 3):                                          # reddit skipped while cooling
        source.gate.arm()
        assert source.poll(NOW + timedelta(minutes=minutes))[0]["payload"]["feed_id"] == "business_standard"
    source.gate.arm()
    retry = source.poll(NOW + timedelta(minutes=21))                   # cooldown over: retried
    assert retry[0]["payload"]["feed_id"] in ("business_standard", "reddit_india_investments")
