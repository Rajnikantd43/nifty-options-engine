"""Upstox company news, stored as point-in-time observations.

`app.market_data.news.normalize` has no import-time side effects, but importing
it loads `app.broker.upstox` and `app.config.settings`, which the isolation
guarantee forbids. The same validation rules are therefore re-implemented here
(https links only, tracking query stripped, future/invalid publication times
rejected, bounded text) and tested independently.

Each article is stored in three explicitly separated parts:
  A  headline  — the provider's heading and summary text, verbatim but bounded
  B  metadata  — verified fields: link, published_at, provider
  C  interpretation — always null in Phase 2 (no sentiment, no NIFTY direction)
Company mapping is stored separately (source `news_upstox_map`), so an article
appearing for a second company does not create a fake story revision. A changed
heading or summary for the same link IS a new revision of the story.

Nothing here is sent to the trading engine or to any LLM prompt.
"""

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from intel.schema_check import check_news
from intel.store import make_record

NAME = "news_upstox"
MAP_NAME = "news_upstox_map"
COVERAGE_NAME = "news_upstox_coverage"
DEFAULT_BATCH = 5
MAX_ROWS_PER_KEY = 100
LATE_OBSERVATION_HOURS = 6


class UniverseError(ValueError):
    pass


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"<[^>]*>", " ", value).split())[:limit]


def load_universe(path: Path, nse_master_rows=None) -> list[dict]:
    """Validated company list. With a master, every ISIN/key/symbol must agree."""
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    companies = document.get("companies")
    if not isinstance(companies, list) or not companies or not document.get("justification"):
        raise UniverseError("universe needs companies and a justification")
    keys = set()
    by_key = None
    if nse_master_rows is not None:
        by_key = {r.get("instrument_key"): r for r in nse_master_rows
                  if isinstance(r, dict) and r.get("segment") == "NSE_EQ"}
    for company in companies:
        key, isin = company.get("instrument_key"), company.get("isin")
        if not key or key != f"NSE_EQ|{isin}" or key in keys:
            raise UniverseError(f"bad or duplicated instrument key for {company.get('symbol')}")
        keys.add(key)
        if by_key is not None:
            row = by_key.get(key)
            if row is None or row.get("trading_symbol") != company.get("symbol"):
                raise UniverseError(f"{company.get('symbol')}: key does not match the NSE master")
    return companies


def normalize_rows(payload: dict, keys, observed_at: datetime):
    """-> (articles {article_id: article}, mapping {(article_id, key)}, per_key counts, excluded)."""
    check_news(payload, keys)
    data = payload["data"]
    articles, mapping, counts, excluded = {}, set(), {}, 0
    for key in keys:
        rows = data.get(key, [])
        if not isinstance(rows, list):
            raise ValueError("malformed company news list")
        counts[key] = 0
        for row in rows[:MAX_ROWS_PER_KEY]:
            try:
                if not isinstance(row, dict):
                    raise ValueError
                raw_time = row.get("published_time")
                if isinstance(raw_time, bool) or not isinstance(raw_time, (int, float)) \
                        or not math.isfinite(raw_time):
                    raise ValueError
                published = datetime.fromtimestamp(raw_time / 1000, timezone.utc)
                if published > observed_at or published.year < 2000:
                    raise ValueError
                heading = _text(row.get("heading"), 300)
                link = row.get("article_link", "")
                url = urlsplit(link) if isinstance(link, str) else None
                if (not heading or url is None or url.scheme != "https" or not url.hostname
                        or url.username or url.password):
                    raise ValueError
                link = urlunsplit((url.scheme, url.netloc.lower(), url.path, "", ""))[:2000]
                article_id = hashlib.sha256(link.encode("utf-8")).hexdigest()[:24]
                if article_id not in articles:
                    articles[article_id] = {
                        "A_headline": {"heading": heading, "summary": _text(row.get("summary"), 600)},
                        "B_metadata": {"article_link": link, "published_at": published.isoformat(),
                                       "provider": "upstox_news_api"},
                        "C_interpretation": None,
                    }
                mapping.add((article_id, key))
                counts[key] += 1
            except (ValueError, TypeError, OverflowError, OSError):
                excluded += 1
    return articles, mapping, counts, excluded


class NewsUpstoxSource:
    name = NAME
    network = True

    def __init__(self, client, companies, options: dict | None = None):
        options = options or {}
        self.client = client
        self.gate = client.gate
        self.companies = list(companies)
        self.keys = [c["instrument_key"] for c in self.companies]
        self.batch = int(options.get("batch_size", DEFAULT_BATCH))
        if not 1 <= self.batch <= 30:
            raise ValueError("batch_size must be 1-30")
        self._next = 0

    def next_batch(self):
        if not self.keys:
            return []
        start = (self._next * self.batch) % len(self.keys)
        self._next += 1
        rotated = self.keys[start:] + self.keys[:start]
        return rotated[:self.batch]

    def poll(self, now: datetime) -> list[dict]:
        batch = self.next_batch()
        if not batch:
            return []
        payload = self.client.news(batch)
        articles, mapping, counts, excluded = normalize_rows(payload, batch, now)
        records = []
        for article_id, body in articles.items():
            published = datetime.fromisoformat(body["B_metadata"]["published_at"])
            late = (now - published).total_seconds() > LATE_OBSERVATION_HOURS * 3600
            records.append(make_record(
                NAME, article_id, body, observed_at=now, collected_at=now,
                source_time=published, available_at=now, collection_mode="LIVE",
                quality_flags=["OBSERVED_MORE_THAN_6H_AFTER_PUBLICATION"] if late else [],
                provenance={"method": "rest_news", "provider": "upstox", "endpoint": "v2/news",
                            "page": 1, "page_size": 100}))
        for article_id, key in sorted(mapping):
            records.append(make_record(
                MAP_NAME, f"{article_id}|{key}", {"article_id": article_id, "instrument_key": key,
                                                  "mapping": "PROVIDER_CATEGORY_INSTRUMENT_KEY"},
                observed_at=now, collected_at=now, available_at=now, collection_mode="LIVE",
                provenance={"method": "rest_news", "provider": "upstox"}))
        meta = payload.get("metadata")
        page = meta.get("page") if isinstance(meta, dict) else None
        total_pages = page.get("total_pages") if isinstance(page, dict) else None
        records.append(make_record(
            COVERAGE_NAME, f"coverage|{now.isoformat()}",
            {"requested_keys": batch, "articles_per_key": counts, "unique_articles": len(articles),
             "excluded_invalid_or_future": excluded,
             "additional_pages_available": (total_pages > 1) if isinstance(total_pages, (int, float)) else None,
             "universe_size": len(self.keys), "batch_size": self.batch},
            observed_at=now, collected_at=now, available_at=now, collection_mode="LIVE",
            provenance={"method": "rest_news", "provider": "upstox"}))
        return records
