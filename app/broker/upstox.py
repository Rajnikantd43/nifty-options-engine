"""Adapter for the documented Upstox OAuth, profile and market-data endpoints.

Endpoints used, all verified against the official documentation on 2026-09-28:

    POST /v2/login/authorization/token          exchange_code
    GET  /v2/user/profile                       check_connection
    GET  /v3/feed/market-data-feed/authorize    feed_authorize
    GET  /v3/historical-candle/...              historical_candles
    GET  /v3/historical-candle/intraday/...     intraday_candles
    GET  /v2/option/contract                    option_contracts
    GET  /v2/option/chain                       option_chain
    GET  /v2/market/holidays                    market_holidays
    GET  /v2/market/timings/{date}              market_timings

There are deliberately NO order-placement methods on this class. Live execution
is not merely disabled by configuration; the code to place an order does not
exist. Market Data Feed V2 is likewise absent: only V3 is implemented.
"""

import logging
import time
from datetime import date
from typing import Any
from urllib.parse import quote

import requests

from app.config.settings import Settings

LOGGER = logging.getLogger(__name__)
BASE_URL = "https://api.upstox.com/v2"
BASE_URL_V3 = "https://api.upstox.com/v3"

# Conservative client-side spacing between market-data requests. The published
# limits are far higher; this exists so a reconnect storm or a tight replay loop
# cannot trip a server-side limit and lock us out mid-session.
_MIN_REQUEST_INTERVAL_SECONDS = 0.12
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3


class BrokerError(RuntimeError):
    """Safe, user-facing broker failure without response or credential data."""


class BrokerAuthError(BrokerError):
    """Credentials are missing, invalid or expired. Requires operator action."""


class BrokerDataError(BrokerError):
    """A market-data request failed or returned an unusable payload."""


class UpstoxClient:
    """Authentication, profile and read-only market data. No order methods."""

    def __init__(self, settings: Settings, session: requests.Session | None = None):
        self.settings = settings
        self.session = session if session is not None else requests.Session()
        self._last_request_at = 0.0

    def __enter__(self) -> "UpstoxClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.session.close()

    def _request(self, method: str, path: str, base: str = BASE_URL,
                 **kwargs: Any) -> dict[str, Any]:
        # Never follow redirects with credentials or retry a single-use auth code.
        try:
            response = self.session.request(
                method, base + path, timeout=kwargs.pop("timeout", (5, 20)),
                allow_redirects=False, **kwargs,
            )
        except requests.Timeout:
            LOGGER.warning("Upstox request timed out")
            raise BrokerError("Upstox timed out. Retry later; login requires a fresh code.") from None
        except requests.RequestException:
            LOGGER.warning("Upstox network request failed")
            raise BrokerError("Cannot connect to Upstox. Check network, proxy, and TLS settings.") from None

        with response:
            status = response.status_code
            if status != 200:
                LOGGER.warning("Upstox request failed (HTTP %d)", status)
                if status == 401:
                    raise BrokerAuthError(
                        "Token or credentials invalid/expired. Obtain a fresh token or log in again."
                    )
                messages = {
                    400: "Upstox rejected the request. Check app settings; login codes are single-use.",
                    403: "Upstox denied access. Check app permissions and account status.",
                    429: "Upstox rate limit reached. Wait before retrying.",
                }
                raise BrokerError(messages.get(status, "Upstox returned an unexpected HTTP response. Retry later."))
            try:
                payload = response.json()
            except ValueError:
                raise BrokerError("Upstox returned malformed JSON.") from None
        if not isinstance(payload, dict):
            raise BrokerError("Upstox returned an invalid response structure.")
        return payload

    def exchange_code(self, code: str) -> str:
        """Exchange once; never log the response or retry this POST automatically."""
        if not all((code, self.settings.upstox_api_key,
                    self.settings.upstox_api_secret, self.settings.upstox_redirect_uri)):
            raise BrokerError("Login requires API key, secret, redirect URI, and authorization code.")
        payload = self._request("POST", "/login/authorization/token", headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }, data={
            "code": code,
            "client_id": self.settings.upstox_api_key,
            "client_secret": self.settings.upstox_api_secret,
            "redirect_uri": self.settings.upstox_redirect_uri,
            "grant_type": "authorization_code",
        })
        token = payload.get("access_token")
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise BrokerError("Upstox response did not contain a valid access token.")
        return token

    def check_connection(self) -> None:
        """Validate a profile response, discarding personal account fields."""
        token = self.settings.upstox_access_token
        if not token or any(c.isspace() for c in token):
            raise BrokerError("Set UPSTOX_ACCESS_TOKEN in .env or run: python main.py login")
        payload = self._request("GET", "/user/profile", headers={
            "Accept": "application/json", "Authorization": f"Bearer {token}",
        })
        data = payload.get("data")
        if payload.get("status") != "success" or not isinstance(data, dict):
            raise BrokerError("Upstox returned an invalid profile response.")
        if data.get("is_active") is False:
            raise BrokerError("Upstox account is inactive. Check account activation with Upstox.")
        if data.get("is_active") is not True:
            raise BrokerError("Upstox profile is missing a valid account status.")
        LOGGER.info("Upstox profile connection verified")

    # ------------------------------------------------------------ market data

    def gift_quote(self) -> dict[str, Any]:
        payload = self._request("GET", "/market-quote/quotes", headers=self._auth_headers(),
                                timeout=(3, 5), params={"instrument_key": "GLOBAL_INDEX|SGX NIFTY"})
        return self._payload_data(payload, expect_list=False)

    def gift_candles(self, reference_day: date | None = None) -> list[list[Any]]:
        key = quote("GLOBAL_INDEX|SGX NIFTY", safe="")
        if reference_day is None:
            path = f"/historical-candle/intraday/{key}/minutes/5"
        else:
            day = reference_day.isoformat()
            path = f"/historical-candle/{key}/minutes/5/{day}/{day}"
        payload = self._request("GET", path, base=BASE_URL_V3,
                                headers=self._auth_headers(), timeout=(3, 5))
        data = self._payload_data(payload, expect_list=False)
        rows = data.get("candles")
        if not isinstance(rows, list):
            raise BrokerDataError("Invalid GIFT Nifty candles")
        return rows

    def news(self, instrument_keys: tuple[str, ...]) -> dict[str, Any]:
        """One bounded read-only request; background refresh handles retries.

        Only the first 100 results are requested. Callers must expose truncation.
        Never queries personal holdings/positions or follows article URLs.
        """
        if not 1 <= len(instrument_keys) <= 30:
            raise ValueError("News requires 1–30 instrument keys")
        payload = self._request("GET", "/news", headers=self._auth_headers(),
                                timeout=(3, 5), params={
                                    "category": "instrument_keys",
                                    "instrument_keys": ",".join(instrument_keys),
                                    "page_number": 1, "page_size": 100,
                                })
        self._payload_data(payload, expect_list=False)
        return payload

    def funds(self) -> dict[str, Any]:
        """READ-ONLY: equity-segment funds and margin (GET /user/get-funds-and-margin).

        Used only to size and display affordability. Never logged. Upstox does not
        serve this endpoint between 00:00 and 05:30 IST.
        """
        payload = self._market_get("/user/get-funds-and-margin", params={"segment": "SEC"})
        data = self._payload_data(payload, expect_list=False)
        equity = data.get("equity") if isinstance(data.get("equity"), dict) else data
        return {"available_margin": equity.get("available_margin"),
                "used_margin": equity.get("used_margin")}

    def _auth_headers(self) -> dict[str, str]:
        token = self.settings.upstox_access_token
        if not token or any(character.isspace() for character in token):
            raise BrokerAuthError(
                "Set UPSTOX_ACCESS_TOKEN in .env or run: python main.py login"
            )
        return {"Accept": "application/json", "Authorization": f"Bearer {token}"}

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        if 0 <= elapsed < _MIN_REQUEST_INTERVAL_SECONDS:
            time.sleep(_MIN_REQUEST_INTERVAL_SECONDS - elapsed)
        self._last_request_at = time.monotonic()

    def _market_get(self, path: str, base: str = BASE_URL,
                    params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET a read-only market endpoint, retrying only transient failures.

        Authentication errors are never retried: a fresh token is required and
        hammering the endpoint would only invite a rate limit.
        """
        headers = self._auth_headers()
        last: BrokerError | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            self._throttle()
            try:
                return self._request("GET", path, base=base, headers=headers, params=params)
            except BrokerAuthError:
                raise
            except BrokerError as error:
                last = error
                transient = "rate limit" in str(error) or "Retry later" in str(error)
                if not transient or attempt == _MAX_ATTEMPTS:
                    break
                backoff = min(2.0 ** attempt, 8.0)
                LOGGER.warning("Retrying market request in %.1fs (attempt %d)", backoff, attempt)
                time.sleep(backoff)
        raise BrokerDataError(str(last) if last else "Market data request failed.")

    @staticmethod
    def _payload_data(payload: dict[str, Any], expect_list: bool) -> Any:
        if payload.get("status") != "success":
            raise BrokerDataError("Upstox reported a non-success status for a market request.")
        data = payload.get("data")
        if expect_list:
            if not isinstance(data, list):
                raise BrokerDataError("Upstox market response did not contain a data list.")
        elif not isinstance(data, dict):
            raise BrokerDataError("Upstox market response did not contain a data object.")
        return data

    def feed_authorize(self) -> str:
        """Return the single-use wss:// URI for Market Data Feed V3.

        The URI embeds a one-time `code` query parameter, so it is a credential.
        It is never logged, never persisted, and is re-fetched on each reconnect.
        """
        payload = self._market_get("/feed/market-data-feed/authorize", base=BASE_URL_V3)
        data = self._payload_data(payload, expect_list=False)
        uri = data.get("authorized_redirect_uri")
        if not isinstance(uri, str) or not uri.startswith("wss://"):
            raise BrokerDataError("Feed authorisation did not return a wss:// endpoint.")
        LOGGER.info("Market data feed V3 authorised")
        return uri

    def historical_candles(self, instrument_key: str, unit: str, interval: int,
                           to_date: date, from_date: date) -> list[list[Any]]:
        """GET /v3/historical-candle/{key}/{unit}/{interval}/{to}/{from}.

        Returns rows of [timestamp, open, high, low, close, volume, open_interest].
        """
        path = (f"/historical-candle/{quote(instrument_key, safe='')}/{unit}/{interval}"
                f"/{to_date.isoformat()}/{from_date.isoformat()}")
        payload = self._market_get(path, base=BASE_URL_V3)
        return self._candles_from(payload)

    def intraday_candles(self, instrument_key: str, unit: str, interval: int) -> list[list[Any]]:
        """GET /v3/historical-candle/intraday/{key}/{unit}/{interval} for today."""
        path = (f"/historical-candle/intraday/{quote(instrument_key, safe='')}"
                f"/{unit}/{interval}")
        payload = self._market_get(path, base=BASE_URL_V3)
        return self._candles_from(payload)

    @staticmethod
    def _candles_from(payload: dict[str, Any]) -> list[list[Any]]:
        data = UpstoxClient._payload_data(payload, expect_list=False)
        candles = data.get("candles")
        if candles is None:
            return []
        if not isinstance(candles, list):
            raise BrokerDataError("Candle payload was not a list.")
        rows: list[list[Any]] = []
        for row in candles:
            # A malformed row is dropped rather than guessed at; the caller's
            # warm-up check will refuse to mark indicators ready if too few
            # usable candles survive.
            if isinstance(row, list) and len(row) >= 6:
                rows.append(row)
        return rows

    def option_contracts(self, instrument_key: str,
                         expiry_date: str | None = None) -> list[dict[str, Any]]:
        """GET /v2/option/contract. Expiries are discovered, never hard-coded."""
        params: dict[str, Any] = {"instrument_key": instrument_key}
        if expiry_date:
            params["expiry_date"] = expiry_date
        payload = self._market_get("/option/contract", params=params)
        data = self._payload_data(payload, expect_list=True)
        return [row for row in data if isinstance(row, dict)]

    def option_chain(self, instrument_key: str, expiry_date: str) -> list[dict[str, Any]]:
        """GET /v2/option/chain for one underlying and one expiry."""
        if not expiry_date:
            raise BrokerDataError("An expiry date is required to fetch an option chain.")
        payload = self._market_get("/option/chain", params={
            "instrument_key": instrument_key, "expiry_date": expiry_date,
        })
        data = self._payload_data(payload, expect_list=True)
        return [row for row in data if isinstance(row, dict)]

    def market_holidays(self) -> list[dict[str, Any]]:
        """GET /v2/market/holidays. Used so weekdays are not assumed tradeable."""
        payload = self._market_get("/market/holidays")
        data = self._payload_data(payload, expect_list=True)
        return [row for row in data if isinstance(row, dict)]

    def market_timings(self, day: date) -> list[dict[str, Any]]:
        """GET /v2/market/timings/{date}. Empty list means the market is shut."""
        payload = self._market_get(f"/market/timings/{day.isoformat()}")
        data = self._payload_data(payload, expect_list=True)
        return [row for row in data if isinstance(row, dict)]
