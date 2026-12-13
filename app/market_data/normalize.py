"""Turn decoded V3 protobuf frames into normalised `Tick` objects.

One important property of the instruments this system analyses:

    NSE_INDEX|Nifty 50 and NSE_INDEX|India VIX are *indices*. They are not
    traded, so the feed carries no volume and no open interest for them. The
    `IndexFullFeed` message has only `ltpc` and `marketOHLC` — there is no
    `vtt` field to read.

That is why `Tick.volume_today` is `None` for indices rather than `0`, and why
`indicators/technical.py` treats a volume-less series explicitly instead of
silently producing a meaningless volume-weighted average. Reporting `0` here
would quietly poison VWAP and every volume-confirmation rule downstream.
"""

from datetime import datetime
from typing import Any

from app.market_data.models import Tick
from app.utils.time_utils import from_epoch_millis, now_ist


def _number(value: Any) -> float | None:
    """Accept only finite numbers. Anything else is treated as absent."""
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        return None
    result = float(value)
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _positive(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and result > 0 else None


def _count(value: Any) -> int | None:
    result = _number(value)
    return None if result is None or result < 0 else int(result)


def _ltpc_time(ltpc: dict[str, Any], fallback: datetime) -> datetime:
    millis = _number(ltpc.get("ltt"))
    if millis is None or millis <= 0:
        return fallback
    return from_epoch_millis(millis)


def _greeks(source: dict[str, Any]) -> dict[str, float | None]:
    greeks = source.get("optionGreeks")
    if not isinstance(greeks, dict):
        return {"delta": None, "gamma": None, "theta": None, "vega": None}
    return {
        "delta": _number(greeks.get("delta")),
        "gamma": _number(greeks.get("gamma")),
        "theta": _number(greeks.get("theta")),
        "vega": _number(greeks.get("vega")),
    }


def _first_quote(market_level: Any) -> dict[str, Any]:
    if not isinstance(market_level, dict):
        return {}
    quotes = market_level.get("bidAskQuote")
    if isinstance(quotes, list) and quotes and isinstance(quotes[0], dict):
        return quotes[0]
    return {}


def tick_from_feed(instrument_key: str, feed: dict[str, Any],
                   received_at: datetime | None = None) -> Tick | None:
    """Build one `Tick`, or `None` if the frame carries no usable last price."""
    fallback = received_at if received_at is not None else now_ist()

    ltpc: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    quote: dict[str, Any] = {}
    is_index = False

    if isinstance(feed.get("ltpc"), dict):
        # mode=ltpc
        ltpc = feed["ltpc"]
    elif isinstance(feed.get("firstLevelWithGreeks"), dict):
        # mode=option_greeks
        extra = feed["firstLevelWithGreeks"]
        ltpc = extra.get("ltpc") if isinstance(extra.get("ltpc"), dict) else {}
        quote = extra.get("firstDepth") if isinstance(extra.get("firstDepth"), dict) else {}
    elif isinstance(feed.get("fullFeed"), dict):
        # mode=full or full_d30
        full = feed["fullFeed"]
        if isinstance(full.get("marketFF"), dict):
            extra = full["marketFF"]
            quote = _first_quote(extra.get("marketLevel"))
        elif isinstance(full.get("indexFF"), dict):
            extra = full["indexFF"]
            is_index = True
        ltpc = extra.get("ltpc") if isinstance(extra.get("ltpc"), dict) else {}

    last_price = _positive(ltpc.get("ltp"))
    if last_price is None:
        # No tradeable price in this frame: nothing to normalise. Common for
        # the initial market_info frame and for pre-open indicative states.
        return None

    greeks = _greeks(extra)
    return Tick(
        instrument_key=instrument_key,
        timestamp=_ltpc_time(ltpc, fallback),
        last_price=last_price,
        close_price=_positive(ltpc.get("cp")),
        last_quantity=_count(ltpc.get("ltq")),
        # Indices carry no traded volume or OI: keep them absent, never zero.
        volume_today=None if is_index else _count(extra.get("vtt")),
        open_interest=None if is_index else _number(extra.get("oi")),
        implied_volatility=None if is_index else _positive(extra.get("iv")),
        bid_price=_positive(quote.get("bidP")),
        ask_price=_positive(quote.get("askP")),
        bid_qty=_count(quote.get("bidQ")),
        ask_qty=_count(quote.get("askQ")),
        average_price=None if is_index else _positive(extra.get("atp")),
        delta=greeks["delta"],
        gamma=greeks["gamma"],
        theta=greeks["theta"],
        vega=greeks["vega"],
        received_at=received_at,          # observability only; None when the caller did not supply it
        exchange_ltt=_exchange_ltt(ltpc),  # observability only; None when the frame had no valid ltt
    )


def _exchange_ltt(ltpc: dict[str, Any]) -> datetime | None:
    millis = _number(ltpc.get("ltt"))
    return from_epoch_millis(millis) if millis is not None and millis > 0 else None


def ticks_from_response(response: dict[str, Any],
                        received_at: datetime | None = None) -> list[Tick]:
    """Normalise every instrument present in one decoded `FeedResponse`."""
    feeds = response.get("feeds")
    if not isinstance(feeds, dict):
        return []
    results: list[Tick] = []
    for instrument_key, feed in feeds.items():
        if not isinstance(feed, dict) or not instrument_key:
            continue
        tick = tick_from_feed(instrument_key, feed, received_at)
        if tick is not None:
            results.append(tick)
    return results


def segment_statuses(response: dict[str, Any]) -> dict[str, str]:
    """Exchange segment states from a `market_info` frame, e.g. NSE_EQ: NORMAL_OPEN."""
    info = response.get("marketInfo")
    if not isinstance(info, dict):
        return {}
    statuses = info.get("segmentStatus")
    if not isinstance(statuses, dict):
        return {}
    return {str(key): str(value) for key, value in statuses.items()}


def candles_from_index_feed(feed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Broker-side OHLC bundled with an index full feed, keyed by interval.

    Used only as a cross-check against locally built candles. The strategy
    always trades from locally constructed, explicitly closed candles.
    """
    full = feed.get("fullFeed")
    if not isinstance(full, dict):
        return {}
    body = full.get("indexFF") or full.get("marketFF")
    if not isinstance(body, dict):
        return {}
    holder = body.get("marketOHLC")
    if not isinstance(holder, dict):
        return {}
    bars = holder.get("ohlc")
    if not isinstance(bars, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for bar in bars:
        if isinstance(bar, dict) and isinstance(bar.get("interval"), str):
            result[bar["interval"]] = bar
    return result
