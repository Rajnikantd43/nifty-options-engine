"""Deterministic pre-filter: public-feed sections that are never market news.

Owner request 2026-10-20 (news quality). Evidence, 12-20 Oct, The Hindu home feed:
these URL sections were labelled NOT_MARKET by the LLM for 86-100% of 673 items,
with no HIGH- and 3 MEDIUM-importance relevant items (all `sport`). Sections with
real market content (news/national, news/cities, news/international, business,
opinion, sci-tech, videos) are NOT filtered; the LLM still labels them.

v2 (2026-10-21, Codex audit CM09): a section is not proof of irrelevance. A headline
with an economy/market/policy term, or a record already marked HIGH importance,
ESCAPES the rule and is labelled by the LLM as before. Excluded items are recorded as
UNASSESSED by the rule (scope NOT_MARKET for consumer compatibility, importance None),
not as a judged LOW-importance story.

A filtered item is never deleted: the raw feed record stays, and the labellers
write an explicit rule record (model "rule", RULE_VERSION) so the decision is
auditable and the item is not paid for. Changing the lists is a new RULE_VERSION.
"""

import re
from urllib.parse import urlsplit

RULE_VERSION = "url-section-v2-2026-10-21"
RULE_MODEL = "rule"
ASSESSMENT = "UNASSESSED_RULE_EXCLUDED"
DENY_SECTIONS = {
    "the_hindu": ("sport", "entertainment", "society", "books", "children", "food", "newsletter",
                  "photos", "life-and-style", "education"),
}
# Conservative: a false escape costs one LLM label; a false exclusion hides a story.
ESCAPE_TERMS = re.compile(
    r"\b(rbi|sebi|reserve bank|repo|interest rates?|inflation|cpi|wpi|gdp|budget|fiscal|tax(es|ation)?|gst|"
    r"rupee|forex|sensex|nifty|stock markets?|shares?|equit(y|ies)|ipo|bonds?|yields?|banks?|banking|loans?|"
    r"credit|waiver|economy|economic|finance minister|monetary|tariffs?|exports?|imports?|trade deal|crude|"
    r"oil prices?|opec|recession|earnings|quarterly results|profit|fii|fdi|sanctions?|war|ceasefire|"
    r"default|bailout|subsid(y|ies)|policy rate|moody|s&p|fitch)\b", re.IGNORECASE)


def _headline(payload):
    return (payload.get("A_headline") or {}).get("heading") or payload.get("headline") or ""


def escapes(record) -> bool:
    payload = record.get("payload") or {}
    return payload.get("importance") == "HIGH" or bool(ESCAPE_TERMS.search(_headline(payload)))


def excluded(record) -> str | None:
    """'feed:/section/' if this public-feed record is in a denied section and does not
    escape the rule, else None."""
    payload = record.get("payload") or {}
    feed = payload.get("feed_id")
    if record.get("source") != "public_news_feeds" or feed not in DENY_SECTIONS:
        return None
    parts = [p for p in urlsplit(payload.get("url") or "").path.split("/") if p]
    if parts and parts[0].lower() in DENY_SECTIONS[feed] and not escapes(record):
        return f"{feed}:/{parts[0].lower()}/"
    return None
