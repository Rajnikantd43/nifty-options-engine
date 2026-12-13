"""Minimal read-only HTTP access for the intelligence collector.

Why not `app.broker.upstox.UpstoxClient`? Importing it loads `app.config`, which
the isolation guarantee forbids (a broken trading config must never stop this
service and vice versa). This module is deliberately smaller:

* GET only, against an explicit allowlist of read-only paths. Anything else —
  orders, portfolio, profile, websocket authorisation — raises before a socket
  is opened.
* One request per armed poll (`OneShotGate`): the collector reserves exactly one
  unit of the persistent budget and then arms the gate, so the budget on disk
  always equals the number of requests made. A second request in the same poll
  raises instead of being sent.
* No in-poll retries. A failure becomes an UNAVAILABLE record and the collector
  backs off; repeating failing requests is never done here.
* The access token is read from the process environment or the `.env` file at
  call time, sent only in the Authorization header, and never stored in a
  record, an exception message or a log line. Response bodies of failed
  requests are discarded; only a short error kind survives.
* Redirects are refused (credentials must not follow a redirect).
"""

import gzip
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

API_V2 = "https://api.upstox.com/v2"
API_V3 = "https://api.upstox.com/v3"
ASSETS = "https://assets.upstox.com/market-quote/instruments/exchange"
# (base, path prefix) pairs that may be requested. Everything is read-only market data.
ALLOWED = (
    (API_V2, "/market-quote/quotes"),
    (API_V3, "/historical-candle/"),
    (API_V2, "/news"),
    (API_V2, "/market/fii"),          # FII activity (cash, index/stock F&O), owner-approved 2026-10-14
    (API_V2, "/market/dii"),          # DII activity (cash only)
)
FII_SEGMENTS = ("NSE_EQ|CASH", "NSE_FO|INDEX_FUTURES", "NSE_FO|INDEX_OPTIONS",
                "NSE_FO|STOCK_FUTURES", "NSE_FO|STOCK_OPTIONS")
DII_SEGMENTS = ("NSE_EQ|CASH",)
MASTER_SEGMENTS = ("global", "MCX", "NSE")    # public files, no credentials sent
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MASTER_BYTES = 64 * 1024 * 1024
TIMEOUT_SECONDS = 15
TOKEN_NAME = "UPSTOX_ACCESS_TOKEN"
# Python's default "Python-urllib/x" agent is blocked by some web firewalls.
USER_AGENT = "Nifty50ShadowResearch/1.0 (read-only market data)"


class ReadError(RuntimeError):
    """A read failed. `kind` is safe to record; nothing else about it is."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class GateClosed(RuntimeError):
    """A request was attempted without an armed budget reservation."""


class OneShotGate:
    """Exactly one request per budget reservation."""

    def __init__(self):
        self._armed = False

    def arm(self) -> None:
        self._armed = True

    def disarm(self) -> None:
        self._armed = False

    def take(self) -> None:
        if not self._armed:
            raise GateClosed("no reserved request for this poll")
        self._armed = False


def env_file_token(env_file: Path | None, key_name: str = TOKEN_NAME):
    """Return a secret provider. Reads at call time so a refreshed token is used."""
    def provider():
        value = os.environ.get(key_name)
        if not value and env_file is not None and Path(env_file).exists():
            for line in Path(env_file).read_text(encoding="utf-8").splitlines():
                name, sep, rest = line.partition("=")
                if sep and name.strip() == key_name:
                    value = rest.strip().strip("'\"")
        if not value or any(c.isspace() for c in value):
            raise ReadError("TOKEN_UNAVAILABLE" if key_name == TOKEN_NAME else "KEY_UNAVAILABLE")
        return value
    return provider


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _urllib_transport(url, headers, timeout, limit):
    opener = urllib.request.build_opener(_NoRedirect())
    request = urllib.request.Request(url, headers=dict(headers, **{"User-Agent": USER_AGENT}), method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(limit + 1)
            return response.status, body
    except urllib.error.HTTPError as error:
        error.close()                                    # body discarded
        return error.code, b""
    except TimeoutError:
        raise ReadError("TIMEOUT") from None
    except (urllib.error.URLError, OSError):
        raise ReadError("NETWORK") from None


def _http_kind(status: int) -> str:
    if status == 401:
        return "HTTP_401_TOKEN"
    if status == 429:
        return "HTTP_429_RATE_LIMIT"
    if 300 <= status < 400:
        return "HTTP_REDIRECT_REFUSED"
    if 400 <= status < 500:
        return f"HTTP_{status}"                       # exact code: 400/403/404 need different fixes
    return f"HTTP_{status // 100}XX"


class ReadOnlyClient:
    def __init__(self, token_provider=None, transport=None, gate: OneShotGate | None = None,
                 timeout: float = TIMEOUT_SECONDS):
        self.token_provider = token_provider
        self.transport = transport or _urllib_transport
        self.gate = gate or OneShotGate()
        self.timeout = timeout
        self.requests_made = 0

    # ------------------------------------------------------------ plumbing
    def _send(self, url, headers, limit):
        self.gate.take()                                 # raises if not reserved
        self.requests_made += 1
        status, body = self.transport(url, headers, self.timeout, limit)
        if status != 200:
            raise ReadError(_http_kind(status))
        if len(body) > limit:
            raise ReadError("RESPONSE_TOO_LARGE")
        return body

    def get_json(self, base: str, path: str, params: dict | None = None) -> dict:
        if not any(base == b and path.startswith(p) for b, p in ALLOWED):
            raise PermissionError("path is not on the read-only allowlist")
        url = base + path + ("?" + urlencode(params) if params else "")
        if urlsplit(url).scheme != "https":
            raise PermissionError("https only")
        token = self.token_provider() if self.token_provider else None
        if not token:
            raise ReadError("TOKEN_UNAVAILABLE")
        body = self._send(url, {"Accept": "application/json",
                                "Authorization": f"Bearer {token}"}, MAX_RESPONSE_BYTES)
        try:
            payload = json.loads(body)
        except ValueError:
            raise ReadError("MALFORMED_JSON") from None
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ReadError("NON_SUCCESS_STATUS")
        return payload

    # ------------------------------------------------------------ endpoints
    def quote(self, instrument_key: str) -> dict:
        """Full market quote for ONE key (mixed-segment batches were rejected in Phase 0)."""
        return self.get_json(API_V2, "/market-quote/quotes", {"instrument_key": instrument_key})

    def daily_candles(self, instrument_key: str, to_day, from_day) -> dict:
        path = (f"/historical-candle/{quote(instrument_key, safe='')}/days/1/"
                f"{to_day.isoformat()}/{from_day.isoformat()}")
        return self.get_json(API_V3, path)

    def news(self, instrument_keys) -> dict:
        keys = list(instrument_keys)
        if not 1 <= len(keys) <= 30:
            raise ValueError("news needs 1-30 instrument keys")
        return self.get_json(API_V2, "/news", {"category": "instrument_keys",
                                               "instrument_keys": ",".join(keys),
                                               "page_number": 1, "page_size": 100})

    def institutional(self, kind: str, from_day=None) -> dict:
        """Daily FII or DII activity (Upstox /v2/market/fii|dii, data from 2026-04-01;
        at most 30 trading days per response). One request for all segments."""
        segments = {"fii": FII_SEGMENTS, "dii": DII_SEGMENTS}.get(kind)
        if segments is None:
            raise ValueError("kind must be 'fii' or 'dii'")
        params = {"data_type": ",".join(segments), "interval": "1D"}
        if from_day is not None:
            params["from"] = from_day.isoformat()
        return self.get_json(API_V2, f"/market/{kind}", params)

    def instrument_master(self, segment: str) -> tuple[bytes, list]:
        """Public instrument master (no Authorization header is sent).
        Returns the exact gzip bytes (to store) and the parsed rows."""
        if segment not in MASTER_SEGMENTS:
            raise PermissionError("unknown master segment")
        body = self._send(f"{ASSETS}/{segment}.json.gz", {"Accept": "application/octet-stream"},
                          MAX_MASTER_BYTES)
        try:
            rows = json.loads(gzip.decompress(body))
        except (OSError, ValueError, EOFError):
            raise ReadError("MALFORMED_MASTER") from None
        if not isinstance(rows, list):
            raise ReadError("MALFORMED_MASTER")
        return body, rows
