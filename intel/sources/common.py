"""Small validation helpers shared by the network adapters."""

import math
from datetime import datetime, timezone

from app.utils.time_utils import IST
from intel.schema_check import check_envelope, check_quote_row

EARLIEST_PLAUSIBLE = datetime(2000, 1, 1, tzinfo=timezone.utc)


def positive(value) -> float:
    if isinstance(value, bool):
        raise ValueError("not a number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError("not a positive finite number")
    return result


def optional_number(value):
    """A finite number, or None. Missing stays missing — never zero."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def epoch_ms(value, observed_at: datetime):
    """Provider epoch-milliseconds -> aware datetime, or None if implausible.

    Implausible = missing, before 2000 (Phase 0 saw a 1980 placeholder on an
    empty quote) or after the moment we observed it. None means UNKNOWN.
    """
    try:
        stamp = datetime.fromtimestamp(positive(value) / 1000, IST)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    if stamp < EARLIEST_PLAUSIBLE or stamp > observed_at:
        return None
    return stamp


def valid_ohlc(o, h, l, c):
    o, h, l, c = (positive(v) for v in (o, h, l, c))
    if h < max(o, l, c) or l > min(o, h, c):
        raise ValueError("inconsistent OHLC")
    return o, h, l, c


def quote_row(payload: dict, instrument_key: str) -> dict:
    """The single quote row for `instrument_key` from a market-quote response.
    Upstox labels rows `SEGMENT:SYMBOL`; identity is checked via instrument_token."""
    check_envelope(payload)
    matches = [row for row in payload["data"].values()
               if isinstance(row, dict) and row.get("instrument_token") == instrument_key]
    if len(matches) != 1:
        # An empty or foreign response is a data problem, not a schema change.
        raise ValueError("missing or ambiguous quote row")
    check_quote_row(matches[0])
    return matches[0]
