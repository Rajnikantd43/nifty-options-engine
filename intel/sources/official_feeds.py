"""Official free feeds: central banks, regulators and governments (owner request
2026-10-27: market-moving statements from official sources only, no X/Twitter API,
no scraping).

Same safety envelope as `public_feeds` (whose reader this reuses): HTTPS-only host
and path allowlist, no redirects, DTD/entity refusal, size and item caps,
headline-and-link only (no page fetched), per-feed cooldown. Each record also
carries the institution, category and region.

Boundaries: research/shadow data only. Nothing here reaches S3, the trading engine,
its AI prompt, risk controls or the morning-brief lean. Labels are produced by the
separate `official_impact` source.

Feeds verified with a single read-only fetch on 2026-10-27 (no redirect allowed):
RBI press releases / speeches / notifications, SEBI, PIB (English, national), Federal
Reserve monetary policy and speeches/testimony, White House presidential actions,
ECB press. The US Treasury press-release feed returned HTTP 404 and is not included.
RBI and SEBI items carry no publication time: their `available_at` is first
observation (PUBLICATION_TIME_UNKNOWN), never a guessed time.
"""

import re
from urllib.parse import parse_qs, urlsplit

from intel.sources.public_feeds import PublicFeedsSource

NAME = "official_feeds"
CATEGORIES = ("central_bank", "regulator", "government")
REGIONS = ("IN", "US", "EU")
FEED_RULES = {
    "rbi.org.in": re.compile(r"^/(pressreleases|speeches|notifications)_rss\.xml$"),
    "www.sebi.gov.in": re.compile(r"^/sebirss\.xml$"),
    "www.pib.gov.in": re.compile(r"^/RssMain\.aspx$"),
    "www.federalreserve.gov": re.compile(r"^/feeds/(press_monetary|speeches_and_testimony|press_all)\.xml$"),
    "www.whitehouse.gov": re.compile(r"^/presidential-actions/feed/$"),
    "www.ecb.europa.eu": re.compile(r"^/rss/press\.xml$"),
}
# PIB serves one all-ministry feed; only this exact English/national query is allowed
# (other forms redirect to a Hindi variant, which the reader refuses).
PIB_QUERY = {"ModId": ["6"], "Lang": ["1"], "Regid": ["3"], "reg": ["3"]}


def validate_feed(feed):
    """Configured, never discovered. Returns the reader's feed shape plus metadata."""
    if not isinstance(feed, dict) or set(feed) != {"id", "institution", "category", "region", "url"}:
        raise ValueError("official feed needs exactly id, institution, category, region and url")
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", feed["id"]):
        raise ValueError("invalid feed id")
    if not isinstance(feed["institution"], str) or not feed["institution"].strip():
        raise ValueError("feed institution is required")
    if feed["category"] not in CATEGORIES or feed["region"] not in REGIONS:
        raise ValueError("unsupported category or region")
    url = urlsplit(feed["url"])
    if (url.scheme != "https" or url.username or url.password or url.port not in (None, 443)
            or url.hostname not in FEED_RULES or not FEED_RULES[url.hostname].fullmatch(url.path)
            or url.fragment):
        raise ValueError("feed URL is not on the official HTTPS allowlist")
    query = parse_qs(url.query, strict_parsing=True) if url.query else {}
    if url.hostname == "www.pib.gov.in":
        if query != PIB_QUERY:
            raise ValueError("PIB feed must use the English national press-release query")
    elif query:
        raise ValueError("query parameters are not allowed for this feed")
    return {"id": feed["id"], "platform": "official", "publisher": feed["institution"].strip(),
            "url": feed["url"], "institution": feed["institution"].strip(),
            "category": feed["category"], "region": feed["region"]}


class OfficialFeedsSource(PublicFeedsSource):
    name = NAME
    validate = staticmethod(validate_feed)

    def parse_options(self, feed):
        return {"source": NAME, "unescape": True,
                "extra": {"institution": feed["institution"], "category": feed["category"],
                          "region": feed["region"]}}
