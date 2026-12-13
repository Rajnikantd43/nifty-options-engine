"""Market-impact labels for official releases (`official_feeds`), owner request 2026-10-27.

The same prompt, schema and model as `market_news` (scope, theme, nifty_impact,
importance, event_key, rationale), written to its OWN store so that nothing which
reads `market_news` changes: the morning-brief lean (a frozen research cohort), the
watcher's news alert and the shadow reviewers' context all stay as they were.

Boundaries: research/shadow only, LLM labels UNVALIDATED, one HTTPS POST per poll under
its own collector budget, point-in-time `available_at` = label completion time.

Deterministic pre-filter (auditable; an excluded item keeps its raw record and gets an
explicit rule record, no paid request), from the feeds as observed on 2026-10-27:
* SEBI: only circulars, regulations and press releases are labelled; enforcement and
  recovery orders against individual entities (26 of 30 items) are not.
* PIB: one all-ministry feed; only headlines with an economy/market/policy term (the
  `relevance_rule` escape list) are labelled.
* RBI, Federal Reserve, ECB, White House: every item is labelled.
Changing these lists is a new RULE_VERSION.
"""
from urllib.parse import urlsplit

from intel.sources import market_news, relevance_rule
from intel.sources.news_sentiment import KEY_NAME, openai_transport
from intel.upstox_read import env_file_token

NAME = "official_impact"
RULE_VERSION = "official-v1-2026-10-27"
SEBI_LABELLED = ("legal/circulars", "legal/regulations", "media-and-notifications/press-releases")


def excluded(record) -> str | None:
    """'feed:reason' when an official item is not worth a label, else None."""
    if record.get("source") != "official_feeds":
        return None
    payload = record.get("payload") or {}
    feed = payload.get("feed_id") or ""
    if feed.startswith("sebi"):
        section = "/".join([p for p in urlsplit(payload.get("url") or "").path.split("/") if p][:2])
        return None if section in SEBI_LABELLED else f"{feed}:/{section}/"
    if feed.startswith("pib"):
        return None if relevance_rule.ESCAPE_TERMS.search(payload.get("headline") or "") else f"{feed}:no-market-term"
    return None


class OfficialImpactSource(market_news.MarketNewsSource):
    name = NAME
    inputs = ("official_feeds",)
    rule_model, rule_version = relevance_rule.RULE_MODEL, RULE_VERSION

    def excluded(self, record):
        return excluded(record)


def build(store, options, env_file):
    return OfficialImpactSource(store, openai_transport(env_file_token(env_file, KEY_NAME), timeout=45), options)
