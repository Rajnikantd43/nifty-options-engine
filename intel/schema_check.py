"""Expected response shapes, checked BEFORE any field is interpreted.

A required field that is missing or of the wrong type raises SchemaMismatch.
The collector then disables that source for the rest of the run instead of
guessing a mapping. `describe()` reports the shape of a live response (keys and
JSON types only, never values) for the validation log.
"""

NUMBER = "number"          # int/float, or a string holding a finite number (Upstox sends both)
STRING = "string"
OBJECT = "object"
LIST = "list"

QUOTE_REQUIRED = {"instrument_token": STRING, "last_price": NUMBER, "last_trade_time": NUMBER}
QUOTE_OPTIONAL = {"ohlc": OBJECT, "net_change": NUMBER, "volume": NUMBER, "oi": NUMBER,
                  "timestamp": STRING, "average_price": NUMBER, "symbol": STRING, "depth": OBJECT}
NEWS_ROW_REQUIRED = {"heading": STRING, "published_time": NUMBER, "article_link": STRING}


class SchemaMismatch(ValueError):
    """The provider response does not have the shape this adapter was built for."""


def _is(value, kind):
    if kind == NUMBER:
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            return True
        if isinstance(value, str):
            try:
                float(value)
                return True
            except ValueError:
                return False
        return False
    return isinstance(value, {STRING: str, OBJECT: dict, LIST: list}[kind])


def _require(row, required, where):
    problems = [f"{where}.{k}: missing" for k in required if k not in row]
    problems += [f"{where}.{k}: expected {t}" for k, t in required.items()
                 if k in row and row[k] is not None and not _is(row[k], t)]
    if problems:
        raise SchemaMismatch("; ".join(problems))


def check_envelope(payload, data_kind=OBJECT):
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise SchemaMismatch("envelope: status != success")
    if not _is(payload.get("data"), data_kind):
        raise SchemaMismatch(f"envelope: data is not an {data_kind}")


def check_quote_row(row):
    if not isinstance(row, dict):
        raise SchemaMismatch("quote row is not an object")
    _require(row, QUOTE_REQUIRED, "quote")
    for k, t in QUOTE_OPTIONAL.items():
        if row.get(k) is not None and not _is(row[k], t):
            raise SchemaMismatch(f"quote.{k}: expected {t}")


def check_candles(payload):
    check_envelope(payload)
    candles = payload["data"].get("candles")
    if not isinstance(candles, list):
        raise SchemaMismatch("candles: data.candles is not a list")
    for row in candles[:5]:
        if not isinstance(row, list) or len(row) < 5 or not isinstance(row[0], str):
            raise SchemaMismatch("candles: row is not [timestamp, o, h, l, c, ...]")


def check_news(payload, keys):
    check_envelope(payload)
    for key in keys:
        rows = payload["data"].get(key, [])
        if not isinstance(rows, list):
            raise SchemaMismatch(f"news.{key}: not a list")
        for row in rows[:5]:
            if not isinstance(row, dict):
                raise SchemaMismatch(f"news.{key}: row is not an object")
            _require(row, NEWS_ROW_REQUIRED, f"news.{key}")


def describe(value, depth=0):
    """Shape only — key names and JSON types, never values (safe to log)."""
    if depth > 3:
        return "..."
    if isinstance(value, dict):
        return {k: describe(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        return [describe(value[0], depth + 1)] if value else []
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "numeric-string" if _is(value, NUMBER) else "string"
    return "null" if value is None else type(value).__name__
