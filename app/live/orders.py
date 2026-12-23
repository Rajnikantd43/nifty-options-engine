"""Upstox order client: place, modify, cancel, order status and positions.

Kept apart from `UpstoxClient` (market data only) so the paper engine has no
path to an order endpoint. Only `app.live.executor` constructs this, and only
when PAPER_MODE=false.

A place request is NEVER retried: after a timeout the order may exist, so the
outcome is reported as UNCERTAIN and the caller stops trading until it is
checked by tag. Order IDs and tags are logged; tokens and balances are not.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import requests

from app.config.settings import Settings
from app.utils.logging import get_logger

LOGGER = get_logger("live.orders")

HFT_URL = "https://api-hft.upstox.com"
API_URL = "https://api.upstox.com"
# Terminal states; everything else (open, trigger pending, validation pending,
# put order req received, modify pending, ...) is still working at the exchange.
COMPLETE, REJECTED, CANCELLED = "complete", "rejected", "cancelled"
TERMINAL = {COMPLETE, REJECTED, CANCELLED}
ENGINE_PRODUCT = "I"            # every engine order is intraday


class OrderError(RuntimeError):
    """The broker refused or failed the request; the order does not exist / did not change."""


class OrderUncertain(RuntimeError):
    """No answer from the broker: the request may or may not have taken effect."""


@dataclass(frozen=True)
class OrderStatus:
    order_id: str
    status: str
    filled_quantity: int
    pending_quantity: int
    average_price: float
    message: str = ""

    @property
    def terminal(self) -> bool:
        # "complete" with nothing filled is a reply caught half-updated, not an end: acting on it would
        # forget a position (a BUY) or sell twice (a SELL). It is read again.
        return self.status in TERMINAL and not (self.status == COMPLETE and self.filled_quantity <= 0)


def _finite(value: Any, what: str) -> float:
    """A finite number, else OrderError with a fixed message (23 Nov, strict reads)."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise OrderError(f"{what} unreadable") from None
    if not math.isfinite(number):
        raise OrderError(f"{what} not finite")
    return number


def _whole(value: Any, what: str) -> int:
    number = _finite(value, what)
    if number != int(number):
        raise OrderError(f"{what} not a whole number")
    return int(number)


def _holding_key(row: dict[str, Any]) -> str:
    """Upstox sends one row per instrument AND product. The engine trades only intraday ("I"), so
    only that row may answer for its instrument; any other product (the owner's own delivery
    position in the same contract) is reported as "<instrument> [<product>]", never merged in."""
    token, product = str(row.get("instrument_token")), str(row.get("product") or "").strip().upper()
    return token if product in ("", ENGINE_PRODUCT) else f"{token} [{product}]"


class UpstoxOrderClient:
    def __init__(self, settings: Settings, session: requests.Session | None = None):
        self.settings = settings
        self.session = session if session is not None else requests.Session()
        proxy = settings.live.order_proxy_url
        if proxy:
            self.session.proxies.update({"https": proxy, "http": proxy})

    def _headers(self) -> dict[str, str]:
        token = self.settings.upstox_access_token
        if not token or any(c.isspace() for c in token):
            raise OrderError("No valid Upstox access token.")
        return {"Accept": "application/json", "Content-Type": "application/json",
                "Authorization": f"Bearer {token}"}

    def _call(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self.session.request(method, url, headers=self._headers(),
                                            timeout=(5, 10), allow_redirects=False, **kwargs)
        except requests.Timeout:
            raise OrderUncertain(f"{method} {url.rsplit('/', 1)[-1]} timed out") from None
        except requests.ConnectionError:
            # The request may not have left the machine, but we cannot prove it.
            raise OrderUncertain(f"{method} {url.rsplit('/', 1)[-1]} connection failed") from None
        except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError) as error:
            # The broker was already answering when the reply broke off: it has seen the request.
            raise OrderUncertain(f"{method} {url.rsplit('/', 1)[-1]} reply cut off "
                                 f"({type(error).__name__})") from None
        except requests.RequestException as error:
            raise OrderError(f"request failed: {type(error).__name__}") from None
        with response:
            try:
                payload = response.json()
            except ValueError:
                payload = None
        if response.status_code >= 500 or response.status_code == 408:
            raise OrderUncertain(f"HTTP {response.status_code} from broker")
        if response.status_code == 200 and not (isinstance(payload, dict) and payload.get("status")):
            # Accepted, but the answer cannot be read. Calling this a refusal would let a caller
            # send a second order beside one that exists.
            raise OrderUncertain(f"HTTP 200 with an unreadable reply to {method} {url.rsplit('/', 1)[-1]}")
        if response.status_code != 200 or payload.get("status") != "success":
            errors = payload.get("errors") if isinstance(payload, dict) else None
            first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
            code = first.get("errorCode") or first.get("error_code") or ""
            message = first.get("message") or ""
            raise OrderError(f"HTTP {response.status_code} {code} {message}".strip())
        data = payload.get("data")
        return data if isinstance(data, (dict, list)) else {}

    # ----------------------------------------------------------------- orders

    def place(self, *, instrument_token: str, side: str, quantity: int, order_type: str,
              price: float, trigger_price: float = 0.0, tag: str) -> str:
        body = {"quantity": int(quantity), "product": ENGINE_PRODUCT, "validity": "DAY",
                "price": round(float(price), 2), "tag": tag[:40],
                "instrument_token": instrument_token, "order_type": order_type,
                "transaction_type": side, "disclosed_quantity": 0,
                "trigger_price": round(float(trigger_price), 2), "is_amo": False,
                "slice": False}
        data = self._call("POST", f"{HFT_URL}/v3/order/place", json=body)
        ids = data.get("order_ids") if isinstance(data, dict) else None
        if not isinstance(ids, list) or len(ids) != 1 or not ids[0]:
            raise OrderUncertain(f"place returned {len(ids) if isinstance(ids, list) else 'no'} order ids")
        LOGGER.info("Order placed %s %s %s x%d tag=%s id=%s", side, order_type,
                    instrument_token, quantity, tag, ids[0])
        return str(ids[0])

    def modify(self, order_id: str, *, order_type: str, price: float, trigger_price: float,
               quantity: int | None = None) -> None:
        body: dict[str, Any] = {"order_id": order_id, "order_type": order_type, "validity": "DAY",
                                "price": round(float(price), 2),
                                "trigger_price": round(float(trigger_price), 2)}
        if quantity is not None:
            body["quantity"] = int(quantity)
        self._call("PUT", f"{HFT_URL}/v3/order/modify", json=body)
        LOGGER.info("Order modified id=%s price=%.2f trigger=%.2f", order_id, price, trigger_price)

    def cancel(self, order_id: str) -> None:
        self._call("DELETE", f"{HFT_URL}/v3/order/cancel", params={"order_id": order_id})
        LOGGER.info("Order cancel requested id=%s", order_id)

    def status(self, order_id: str) -> OrderStatus:
        data = self._call("GET", f"{API_URL}/v2/order/details", params={"order_id": order_id})
        if not isinstance(data, dict):
            raise OrderError("order details missing")
        return OrderStatus(order_id=order_id, status=str(data.get("status") or "").lower(),
                           filled_quantity=_whole(data.get("filled_quantity") or 0, "filled quantity"),
                           pending_quantity=_whole(data.get("pending_quantity") or 0, "pending quantity"),
                           average_price=_finite(data.get("average_price") or 0.0, "average price"),
                           message=str(data.get("status_message") or ""))

    def order_book(self) -> list[dict[str, Any]]:
        """Rows that cannot be read are dropped, but a reply that is no list at all is an error: read
        as an empty book it would "prove" that an order never reached the exchange."""
        data = self._call("GET", f"{API_URL}/v2/order/retrieve-all")
        if not isinstance(data, list):
            raise OrderError("order book reply malformed")
        return [row for row in data if isinstance(row, dict)]

    def positions(self) -> dict[str, int]:
        """instrument_token -> net quantity, intraday and carried, non-zero only. A reply that is no
        list is an error, never a flat account: the exit path cancels the stop of a flat position."""
        rows = self._call("GET", f"{API_URL}/v2/portfolio/short-term-positions")
        if not isinstance(rows, list):
            raise OrderError("positions reply malformed")
        held: dict[str, int] = {}
        for r in rows:
            if not isinstance(r, dict):
                raise OrderError("positions row malformed")
            quantity = _whole(r.get("quantity") or 0, "position quantity")
            if quantity:
                key = _holding_key(r)
                held[key] = held.get(key, 0) + quantity
        return {k: v for k, v in held.items() if v}

    # 23 Nov (rc-.46): strict reads for START reconciliation and halt recovery. Same results as
    # order_book()/positions() for a well-formed reply; anything else raises OrderError with a
    # fixed message, so an unreadable answer can never clear a halt or look like a flat account.
    def order_book_checked(self) -> list[dict[str, Any]]:
        data = self._call("GET", f"{API_URL}/v2/order/retrieve-all")
        if not isinstance(data, list):
            raise OrderError("order book reply malformed")
        for row in data:
            if not isinstance(row, dict) or not str(row.get("order_id") or "").strip() \
                    or not str(row.get("status") or "").strip():
                raise OrderError("order book row malformed")
            # Every numeric field reconciliation may read must be absent/null or a finite number.
            for name in ("quantity", "filled_quantity", "pending_quantity"):
                if row.get(name) not in (None, ""):
                    _whole(row[name], "order quantity")
            for name in ("price", "average_price", "trigger_price"):
                if row.get(name) not in (None, ""):
                    _finite(row[name], "order price")
        return data

    def positions_checked(self) -> dict[str, int]:
        data = self._call("GET", f"{API_URL}/v2/portfolio/short-term-positions")
        if not isinstance(data, list):
            raise OrderError("positions reply malformed")
        held: dict[str, int] = {}
        for row in data:
            if not isinstance(row, dict) or not row.get("instrument_token") or row.get("quantity") in (None, ""):
                raise OrderError("positions row malformed")
            number = _whole(row["quantity"], "position quantity")
            if number:
                key = _holding_key(row)                             # same mapping as positions()
                held[key] = held.get(key, 0) + number
        return {k: v for k, v in held.items() if v}

    def broker_state(self) -> tuple[dict[str, int], list[dict[str, Any]]]:
        """Entry-time isolation read (13 Nov): (non-zero positions, working orders), fresh from the
        broker. Unlike `positions()` / `order_book()` (tolerant, used by reconciliation), any reply
        that is not exactly the documented shape raises OrderError: an unreadable answer must never
        look like a flat account.

        Latency: a fill can reach the order book before the positions feed. Every quantity the
        order book shows as filled today must already be in the positions' day buy/sell totals for
        that instrument and product; otherwise positions are lagging and OrderError is raised (the
        caller fails closed and re-reads at the next entry)."""

        def whole(value: Any, what: str) -> int:
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise OrderError(f"{what} unreadable") from None
            if number != number or number != int(number):
                raise OrderError(f"{what} not a whole number")
            return int(number)

        rows = self._call("GET", f"{API_URL}/v2/portfolio/short-term-positions")
        if not isinstance(rows, list):
            raise OrderError("positions reply malformed")
        held: dict[str, int] = {}
        day: dict[tuple[str, str], list[int]] = {}       # (instrument, product) -> [day buy, day sell]
        for row in rows:
            if not isinstance(row, dict) or not row.get("instrument_token"):
                raise OrderError("positions row malformed")
            quantity = whole(row.get("quantity"), "position quantity")
            # Upstox gives one row per instrument AND product: rows are never netted against
            # each other (a long in one product and a short in another is not "flat").
            token, product = str(row["instrument_token"]), str(row.get("product") or "").strip().upper()
            totals = day.setdefault((token, product), [0, 0])
            totals[0] += whole(row.get("day_buy_quantity"), "position day buy quantity")
            totals[1] += whole(row.get("day_sell_quantity"), "position day sell quantity")
            if quantity:
                key = f"{token} [{product}]" if product else token
                held[key] = held.get(key, 0) + quantity
        book = self._call("GET", f"{API_URL}/v2/order/retrieve-all")
        if not isinstance(book, list):
            raise OrderError("order book reply malformed")
        working = []
        fills: dict[tuple[str, str], list[int]] = {}
        for row in book:
            if not isinstance(row, dict) or not row.get("order_id") or not str(row.get("status") or "").strip():
                raise OrderError("order book row malformed")
            if str(row["status"]).strip().lower() not in TERMINAL:
                working.append(row)     # open, trigger pending, cancel/modify pending, req received, ...
            filled = whole(row.get("filled_quantity") or 0, "order filled quantity")
            if filled:
                side = str(row.get("transaction_type") or "").upper()
                if side not in ("BUY", "SELL") or not row.get("instrument_token"):
                    raise OrderError("filled order without side or instrument")
                key = (str(row["instrument_token"]), str(row.get("product") or "").strip().upper())
                fills.setdefault(key, [0, 0])[0 if side == "BUY" else 1] += filled
        for key, (bought, sold) in fills.items():
            seen = day.get(key, [0, 0])
            if bought > seen[0] or sold > seen[1]:
                raise OrderError(f"positions lag the order book for {key[0]}: filled {bought}/{sold}, "
                                 f"positions show {seen[0]}/{seen[1]}")
        return {k: v for k, v in held.items() if v}, working

    def registered_ips(self) -> bool:
        """True when the account has a static IP registered (required for API orders)."""
        data = self._call("GET", f"{API_URL}/v2/user/ip")
        values = data.values() if isinstance(data, dict) else data
        return any(bool(value) for value in values)

    def available_funds(self) -> float:
        data = self._call("GET", f"{API_URL}/v2/user/get-funds-and-margin", params={"segment": "SEC"})
        equity = data.get("equity") if isinstance(data, dict) and isinstance(data.get("equity"), dict) else data
        # 11 Nov 2026: a reply without a usable figure is "funds unknown" (the caller skips the
        # entry and says why), never a silent Rs 0 reported as "insufficient funds".
        value = equity.get("available_margin") if isinstance(equity, dict) else None
        try:
            funds = float(value)
        except (TypeError, ValueError):
            raise OrderError("funds reply has no usable available_margin") from None
        if funds != funds or funds in (float("inf"), float("-inf")):
            raise OrderError("funds reply has no usable available_margin")
        return funds
