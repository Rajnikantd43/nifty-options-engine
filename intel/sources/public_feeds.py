"""Bounded public RSS/Atom headlines from allowlisted news and social feeds."""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import re
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

from intel.store import make_record
from intel.upstox_read import OneShotGate

NAME = "public_news_feeds"
MAX_RESPONSE_BYTES = 2_000_000
MAX_ITEMS = 50
TIMEOUT_SECONDS = 15
FEED_RULES = {
    "www.thehindu.com": re.compile(r"^/feeder/default\.rss$"),
    "www.business-standard.com": re.compile(r"^/rss/home_page_top_stories\.rss$"),
    "www.reddit.com": re.compile(r"^/r/[A-Za-z0-9_]+/new/\.rss$"),
    "www.youtube.com": re.compile(r"^/feeds/videos\.xml$"),
}


class FeedError(RuntimeError):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_feed(feed):
    """Refuse arbitrary hosts/paths; feeds are configured, not discovered."""
    if not isinstance(feed, dict) or set(feed) != {"id", "platform", "publisher", "url"}:
        raise ValueError("feed needs exactly id, platform, publisher and url")
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", feed["id"]):
        raise ValueError("invalid feed id")
    if feed["platform"] not in {"news", "reddit", "youtube"}:
        raise ValueError("unsupported feed platform")
    if not isinstance(feed["publisher"], str) or not feed["publisher"].strip():
        raise ValueError("feed publisher is required")
    url = urlsplit(feed["url"])
    if (url.scheme != "https" or url.username or url.password or url.port not in (None, 443)
            or url.hostname not in FEED_RULES or not FEED_RULES[url.hostname].fullmatch(url.path)
            or url.fragment):
        raise ValueError("feed URL is not on the HTTPS allowlist")
    query = parse_qs(url.query, strict_parsing=True) if url.query else {}
    if url.hostname == "www.youtube.com":
        if set(query) != {"channel_id"} or len(query["channel_id"]) != 1 \
                or not re.fullmatch(r"UC[A-Za-z0-9_-]{20,30}", query["channel_id"][0]):
            raise ValueError("YouTube feed requires one channel_id")
    elif query:
        raise ValueError("query parameters are not allowed for this feed")
    return feed


def _transport(url, timeout=TIMEOUT_SECONDS):
    request = urllib.request.Request(url, headers={
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml",
        "User-Agent": "Nifty50ShadowResearch/1.0 (RSS/Atom reader)",
    }, method="GET")
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        error.close()
        status = error.code
        kind = ("HTTP_429_RATE_LIMIT" if status == 429 else
            "HTTP_REDIRECT_REFUSED" if 300 <= status < 400 else
            f"HTTP_{status}" if status < 500 else "HTTP_5XX")   # exact 4xx: 403/404 need different fixes
        raise FeedError(kind) from None
    except TimeoutError:
        raise FeedError("TIMEOUT") from None
    except (urllib.error.URLError, OSError):
        raise FeedError("NETWORK") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise FeedError("RESPONSE_TOO_LARGE")
    return body


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(node, name):
    for child in node:
        if _local(child.tag) == name:
            text = "".join(child.itertext())
            text = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)
            return " ".join(text.split())
    return ""


def _entry_link(node, atom):
    for child in node:
        if _local(child.tag) != "link":
            continue
        if not atom:
            value = " ".join("".join(child.itertext()).split())
            if value:
                return value
        elif child.attrib.get("rel", "alternate") == "alternate":
            return child.attrib.get("href", "")
    return ""


def _published(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(timezone.utc)


def parse_feed(body, feed, observed_at, source=NAME, extra=None, unescape=False):
    """Return bounded metadata-only article records plus parse counters.

    2026-10-27 (official feeds): `source` names the store the records belong to,
    `extra` adds fixed fields to every item payload and `unescape` decodes HTML
    entities left in titles (RBI). The defaults leave public-feed records
    byte-identical, so their revisions (and labels) are unchanged."""
    if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
        raise FeedError("XML_DTD_REFUSED")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise FeedError("INVALID_XML") from None
    root_name = _local(root.tag)
    if root_name == "feed":
        entries = [node for node in root if _local(node.tag) == "entry"]
        atom = True
    elif root_name == "rss":
        channel = next((node for node in root if _local(node.tag) == "channel"), None)
        entries = [node for node in channel or () if _local(node.tag) == "item"]
        atom = False
    else:
        raise FeedError("UNSUPPORTED_FEED_FORMAT")

    records, rejected, future = [], 0, 0
    for entry in entries[:MAX_ITEMS]:
        title = _child_text(entry, "title")
        if unescape:
            title = " ".join(html.unescape(title).split())
        title = title[:300]
        link = _entry_link(entry, atom)
        parsed_link = urlsplit(link)
        if (not title or parsed_link.scheme != "https" or not parsed_link.hostname
                or parsed_link.username or parsed_link.password):
            rejected += 1
            continue
        published_text = _child_text(entry, "published") or _child_text(entry, "pubdate") \
            or _child_text(entry, "updated")
        published = _published(published_text)
        if published is not None and published > observed_at.astimezone(timezone.utc):
            future += 1
            continue
        remote_id = _child_text(entry, "id") or _child_text(entry, "guid") or link
        record_id = hashlib.sha256(f"{feed['id']}|{remote_id}".encode("utf-8")).hexdigest()[:32]
        body_out = {
            "feed_id": feed["id"], "platform": feed["platform"],
            "publisher": feed["publisher"], "headline": title,
            "url": link[:2000],
            "published_at": published.isoformat() if published else None,
            "content_policy": "HEADLINE_AND_LINK_ONLY; no article page fetched",
        }
        if extra:
            body_out.update(extra)
        records.append(make_record(
            source, record_id, body_out, observed_at=observed_at, collected_at=observed_at,
            source_time=published, available_at=observed_at, collection_mode="LIVE",
            quality_flags=[] if published else ["PUBLICATION_TIME_UNKNOWN"],
            provenance={"method": "rss_atom", "platform": feed["platform"],
                        "publisher": feed["publisher"], "feed_id": feed["id"]}))
    poll = make_record(
        source, f"poll|{feed['id']}|{observed_at.isoformat()}",
        {"feed_id": feed["id"], "platform": feed["platform"], "publisher": feed["publisher"],
         "items_seen": min(len(entries), MAX_ITEMS), "items_stored": len(records),
         "items_rejected": rejected, "future_items_excluded": future},
        observed_at=observed_at, collected_at=observed_at, available_at=observed_at,
        collection_mode="LIVE", provenance={"method": "rss_atom_poll", "feed_id": feed["id"]})
    return records + [poll], {"items_seen": min(len(entries), MAX_ITEMS),
                              "items_stored": len(records), "items_rejected": rejected}


class PublicFeedsSource:
    name = NAME
    network = True
    validate = staticmethod(validate_feed)

    def __init__(self, feeds, options=None, transport=None, gate=None):
        self.feeds = [self.validate(feed) for feed in feeds]
        if not self.feeds or len({feed["id"] for feed in self.feeds}) != len(self.feeds):
            raise ValueError("public feed list must be non-empty with unique ids")
        options = options or {}
        self.max_response_bytes = int(options.get("max_response_bytes", MAX_RESPONSE_BYTES))
        if not 1024 <= self.max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError("max_response_bytes must be between 1024 and 2000000")
        self.transport = transport or _transport
        self.gate = gate or OneShotGate()
        self._next = 0
        self._failures, self._cooldown = {}, {}
        self.status_details = {}

    def parse_options(self, feed):
        return {}                               # public feeds: unchanged records

    @property
    def next_feed_details(self):
        feed = self.feeds[self._next % len(self.feeds)]
        return {"feed_id": feed["id"], "platform": feed["platform"],
                "publisher": feed["publisher"]}

    # Per-feed failure isolation (2026-10-12): the YouTube feed failed 16 of 34 polls
    # (intermittent HTTP errors from YouTube itself), and each failure made the
    # collector back off the WHOLE source, delaying the healthy feeds. A failing
    # feed now gets its own cooldown and the rotation skips it meanwhile.
    FEED_COOLDOWN = timedelta(minutes=20)
    MAX_FEED_COOLDOWN = timedelta(hours=2)

    def _choose(self, now):
        for _ in range(len(self.feeds)):
            feed = self.feeds[self._next % len(self.feeds)]
            self._next += 1
            if self._cooldown.get(feed["id"], now) <= now:
                return feed
        return None

    def poll(self, now):
        self.gate.take()
        feed = self._choose(now)
        if feed is None:                        # every feed cooling down: no request made
            self.status_details = {"feed_id": None, "reason": "all feeds cooling down"}
            return []
        self.status_details = {"feed_id": feed["id"], "platform": feed["platform"],
                               "publisher": feed["publisher"]}
        try:
            body = self.transport(feed["url"])
            if len(body) > self.max_response_bytes:
                raise FeedError("RESPONSE_TOO_LARGE")
            records, counts = parse_feed(body, feed, now, **self.parse_options(feed))
        except FeedError as error:
            failures = self._failures.get(feed["id"], 0) + 1
            self._failures[feed["id"]] = failures
            cooldown = min(self.FEED_COOLDOWN * failures, self.MAX_FEED_COOLDOWN)
            self._cooldown[feed["id"]] = now + cooldown
            self.status_details = {**self.status_details, "error_kind": error.kind,
                                   "feed_cooldown_until": (now + cooldown).isoformat()}
            return [make_record(
                self.name, f"poll|{feed['id']}|{now.isoformat()}",
                {"feed_id": feed["id"], "platform": feed["platform"], "publisher": feed["publisher"],
                 "error_kind": error.kind, "consecutive_failures": failures},
                observed_at=now, collected_at=now, status="UNAVAILABLE", collection_mode="LIVE",
                provenance={"method": "rss_atom_poll", "feed_id": feed["id"]})]
        self._failures.pop(feed["id"], None)
        self._cooldown.pop(feed["id"], None)
        self.status_details = {"feed_id": feed["id"], "platform": feed["platform"],
                               "publisher": feed["publisher"], **counts}
        return records