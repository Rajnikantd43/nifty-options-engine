"""Bounded Upstox company news, fetched off the position-monitoring thread.

Publication and observation times are separate. Replay consumes the recorded
context, never today's news. No article pages are downloaded or scraped.
"""

from copy import deepcopy
from datetime import datetime, timezone
import math
import re
import threading
from urllib.parse import urlsplit, urlunsplit

from app.broker.upstox import BrokerError, UpstoxClient
from app.utils.time_utils import now_ist


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"<[^>]*>", " ", value).split())[:limit]


def normalize(payload, keys, observed_at):
    """Validate, deduplicate, bound and retain only requested-company results."""
    if payload.get("status") != "success" or not isinstance(payload.get("data"), dict):
        raise ValueError("Malformed news response")
    articles, excluded = {}, 0
    for key in keys:
        rows = payload["data"].get(key, [])
        if not isinstance(rows, list):
            raise ValueError("Malformed company news list")
        for row in rows[:100]:
            try:
                if not isinstance(row, dict):
                    raise ValueError()
                raw_time = row.get("published_time")
                if isinstance(raw_time, bool) or not isinstance(raw_time, (int, float)) or not math.isfinite(raw_time):
                    raise ValueError()
                published = datetime.fromtimestamp(raw_time / 1000, timezone.utc)
                if published > observed_at:
                    raise ValueError()
                headline = _text(row.get("heading"), 300)
                link = row.get("article_link", "")
                url = urlsplit(link) if isinstance(link, str) else None
                if (not headline or url is None or url.scheme != "https" or not url.hostname
                        or url.username or url.password):
                    raise ValueError()
                # Tracking query strings must not defeat duplicate detection.
                link = urlunsplit((url.scheme, url.netloc.lower(), url.path, "", ""))[:2000]
                identity = (headline.casefold(), published.isoformat())
                existing = next((item for item in articles.values() if item["article_link"] == link), None)
                existing = existing or articles.get(identity)
                if existing is not None:
                    if key not in existing["instrument_keys"]:
                        existing["instrument_keys"].append(key)
                    continue
                articles[identity] = {
                    "heading": headline, "summary": _text(row.get("summary"), 600),
                    "article_link": link, "published_at": published.isoformat(),
                    "observed_at": observed_at.isoformat(), "instrument_keys": [key],
                }
            except (ValueError, TypeError, OverflowError, OSError):
                excluded += 1
    metadata = payload.get("metadata")
    page = metadata.get("page") if isinstance(metadata, dict) else None
    total_pages = page.get("total_pages") if isinstance(page, dict) else None
    truncated = total_pages > 1 if isinstance(total_pages, (int, float)) else None
    return {
        "fetched_at": observed_at.isoformat(),
        "articles": sorted(articles.values(), key=lambda item: item["published_at"], reverse=True),
        "excluded_invalid_or_future": excluded, "additional_pages_available": truncated,
    }


class NewsService:
    """Optional background cache. Failures are explicit, never silently neutral."""

    def __init__(self, settings, client=None, clock=now_ist):
        self.config = settings.news
        # Never share requests.Session with live market-data requests.
        self.client = client if client is not None else UpstoxClient(settings)
        self.clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._cache = None
        self._last_error = None

    def start(self):
        if self.config.enabled and self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name="upstox-news", daemon=True)
            self._thread.start()

    def _run(self):
        try:
            while not self._stop.is_set():
                self.refresh()
                if self._stop.wait(self.config.refresh_seconds):
                    break
        finally:
            self.client.session.close()

    def refresh(self):
        """Blocking fetch, called only by the worker or explicit diagnostic."""
        if not self.config.enabled:
            return
        try:
            payload = self.client.news(self.config.instrument_keys)
            result = normalize(payload, self.config.instrument_keys, self.clock())
            with self._lock:
                self._cache, self._last_error = result, None
        except Exception as error:
            # Do not retain exception strings, response bodies or credentials.
            reason = "UPSTOX_UNAVAILABLE" if isinstance(error, BrokerError) else "INVALID_NEWS_RESPONSE"
            with self._lock:
                self._last_error = reason

    def snapshot(self, moment):
        with self._lock:
            cache, error = self._cache, self._last_error
        cache = deepcopy(cache)  # refresh replaces, never mutates, the published cache
        context = {
            "source": "Upstox News API", "status": "DISABLED",
            "coverage": "LIMITED_COMPANY_NEWS_NOT_INDEX_OR_GLOBAL_COVERAGE",
            "requested_instrument_keys": list(self.config.instrument_keys),
            "max_age_hours": self.config.max_age_hours, "articles": [],
            "fetched_at": cache["fetched_at"] if cache else None,
            "last_error": error,
        }
        if not self.config.enabled:
            return context
        if error:
            context["status"] = "UNAVAILABLE"
            return context
        if cache is None:
            context["status"] = "PENDING"
            return context
        age = (moment - datetime.fromisoformat(cache["fetched_at"])).total_seconds()
        context["fetch_age_seconds"] = round(age, 1)
        if not 0 <= age <= self.config.cache_stale_seconds:
            context["status"] = "STALE" if age >= 0 else "NOT_YET_OBSERVED"
            return context
        fresh = []
        for article in cache["articles"]:
            age = (moment - datetime.fromisoformat(article["published_at"])).total_seconds()
            if 0 <= age <= self.config.max_age_hours * 3600:
                fresh.append(dict(article, age_seconds=round(age, 1)))
        context.update(
            status="AVAILABLE" if fresh else "NO_RECENT_NEWS",
            articles=fresh[:self.config.max_articles],
            eligible_article_count=len(fresh),
            omitted_by_article_limit=max(0, len(fresh) - self.config.max_articles),
            excluded_old_articles=len(cache["articles"]) - len(fresh),
            excluded_invalid_or_future=cache["excluded_invalid_or_future"],
            additional_pages_available=cache["additional_pages_available"],
        )
        return context

    def close(self, timeout=10.0):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            return not self._thread.is_alive()
        else:
            self.client.session.close()
            return True
