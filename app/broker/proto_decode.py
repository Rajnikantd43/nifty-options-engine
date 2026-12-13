"""Protobuf wire-format decoder for Upstox Market Data Feed V3.

The schema below is transcribed field-for-field from the official V3 descriptor:
https://assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto

Why a hand-written decoder instead of generated code:

* No `protoc` build step, which on Windows is the most common setup failure.
* No generated-code / runtime-library version skew.
* Absent fields stay absent. Generated proto3 classes return 0.0 for an unset
  double, which would be indistinguishable from a real zero. This system must
  never fabricate a price, OI or IV, so the distinction matters. Decoded
  messages are plain dicts containing only the fields actually on the wire.

The decoder is schema-driven and ignores unknown field numbers, so an additive
change to the upstream schema degrades to "field not seen" rather than a crash.
"""

import struct
from typing import Any, Iterator


class ProtoDecodeError(ValueError):
    """The payload is not valid protobuf, or is truncated."""


# --------------------------------------------------------------------- schema

# kind ::= "double" | "int64" | "bool" | "string"
#        | "msg:<Message>" | "enum:<Enum>" | "map:<kind>"
# Each entry: field number -> (attribute name, kind, repeated)
_Field = tuple[str, str, bool]

SCHEMA: dict[str, dict[int, _Field]] = {
    "LTPC": {
        1: ("ltp", "double", False),
        2: ("ltt", "int64", False),
        3: ("ltq", "int64", False),
        4: ("cp", "double", False),
        5: ("iep", "msg:DoubleValue", False),
    },
    "DoubleValue": {1: ("value", "double", False)},
    "Quote": {
        1: ("bidQ", "int64", False),
        2: ("bidP", "double", False),
        3: ("askQ", "int64", False),
        4: ("askP", "double", False),
    },
    "MarketLevel": {1: ("bidAskQuote", "msg:Quote", True)},
    "OHLC": {
        1: ("interval", "string", False),
        2: ("open", "double", False),
        3: ("high", "double", False),
        4: ("low", "double", False),
        5: ("close", "double", False),
        6: ("vol", "int64", False),
        7: ("ts", "int64", False),
    },
    "MarketOHLC": {1: ("ohlc", "msg:OHLC", True)},
    "OptionGreeks": {
        1: ("delta", "double", False),
        2: ("theta", "double", False),
        3: ("gamma", "double", False),
        4: ("vega", "double", False),
        5: ("rho", "double", False),
    },
    "MarketFullFeed": {
        1: ("ltpc", "msg:LTPC", False),
        2: ("marketLevel", "msg:MarketLevel", False),
        3: ("optionGreeks", "msg:OptionGreeks", False),
        4: ("marketOHLC", "msg:MarketOHLC", False),
        5: ("atp", "double", False),
        6: ("vtt", "int64", False),
        7: ("oi", "double", False),
        8: ("iv", "double", False),
        9: ("tbq", "double", False),
        10: ("tsq", "double", False),
        11: ("iep", "double", False),
        12: ("rp", "double", False),
        13: ("ieq", "int64", False),
        14: ("iiqTotal", "int64", False),
        15: ("iiqM", "int64", False),
        16: ("casEligible", "bool", False),
    },
    "IndexFullFeed": {
        1: ("ltpc", "msg:LTPC", False),
        2: ("marketOHLC", "msg:MarketOHLC", False),
    },
    "FullFeed": {
        1: ("marketFF", "msg:MarketFullFeed", False),
        2: ("indexFF", "msg:IndexFullFeed", False),
    },
    "FirstLevelWithGreeks": {
        1: ("ltpc", "msg:LTPC", False),
        2: ("firstDepth", "msg:Quote", False),
        3: ("optionGreeks", "msg:OptionGreeks", False),
        4: ("vtt", "int64", False),
        5: ("oi", "double", False),
        6: ("iv", "double", False),
    },
    "Feed": {
        1: ("ltpc", "msg:LTPC", False),
        2: ("fullFeed", "msg:FullFeed", False),
        3: ("firstLevelWithGreeks", "msg:FirstLevelWithGreeks", False),
        4: ("requestMode", "enum:RequestMode", False),
    },
    "StatusInfo": {
        1: ("status", "string", False),
        2: ("updatedTime", "int64", False),
    },
    "MarketInfo": {
        1: ("segmentStatus", "map:enum:MarketStatus", True),
        2: ("casMarketStatus", "map:msg:StatusInfo", True),
        3: ("preOpenSessionStatus", "map:msg:StatusInfo", True),
    },
    "FeedResponse": {
        1: ("type", "enum:Type", False),
        2: ("feeds", "map:msg:Feed", True),
        3: ("currentTs", "int64", False),
        4: ("marketInfo", "msg:MarketInfo", False),
    },
}

ENUMS: dict[str, dict[int, str]] = {
    "Type": {0: "initial_feed", 1: "live_feed", 2: "market_info"},
    "RequestMode": {0: "ltpc", 1: "full_d5", 2: "option_greeks", 3: "full_d30"},
    "MarketStatus": {
        0: "PRE_OPEN_START", 1: "PRE_OPEN_END", 2: "NORMAL_OPEN",
        3: "NORMAL_CLOSE", 4: "CLOSING_START", 5: "CLOSING_END",
    },
}

WIRE_VARINT = 0
WIRE_FIXED64 = 1
WIRE_LENGTH = 2
WIRE_FIXED32 = 5

_MAX_VARINT_BYTES = 10
_SIGN_BIT = 1 << 63
_TWO_64 = 1 << 64


# ---------------------------------------------------------------- primitives

def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    start = pos
    while True:
        if pos >= len(data):
            raise ProtoDecodeError("Truncated varint.")
        if pos - start >= _MAX_VARINT_BYTES:
            raise ProtoDecodeError("Varint longer than 10 bytes.")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _to_signed_64(value: int) -> int:
    value &= _TWO_64 - 1
    return value - _TWO_64 if value & _SIGN_BIT else value


def _skip(data: bytes, pos: int, wire_type: int) -> int:
    """Advance past a field whose number is not in the schema."""
    if wire_type == WIRE_VARINT:
        _, pos = _read_varint(data, pos)
        return pos
    if wire_type == WIRE_FIXED64:
        return _require(data, pos, 8)
    if wire_type == WIRE_FIXED32:
        return _require(data, pos, 4)
    if wire_type == WIRE_LENGTH:
        length, pos = _read_varint(data, pos)
        return _require(data, pos, length)
    # Groups (3, 4) were removed in proto3 and never appear in this schema.
    raise ProtoDecodeError(f"Unsupported protobuf wire type {wire_type}.")


def _require(data: bytes, pos: int, count: int) -> int:
    if count < 0 or pos + count > len(data):
        raise ProtoDecodeError("Truncated protobuf field.")
    return pos + count


def _iter_fields(data: bytes) -> Iterator[tuple[int, int, int]]:
    """Yield (field_number, wire_type, position_after_tag)."""
    pos = 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        number, wire_type = tag >> 3, tag & 0x07
        if number == 0:
            raise ProtoDecodeError("Field number 0 is invalid.")
        yield number, wire_type, pos
        pos = _skip(data, pos, wire_type)


# ------------------------------------------------------------------- decoding

def _decode_scalar(kind: str, data: bytes, pos: int, wire_type: int) -> Any:
    if kind == "double":
        if wire_type != WIRE_FIXED64:
            raise ProtoDecodeError("Expected fixed64 for a double field.")
        _require(data, pos, 8)
        return struct.unpack_from("<d", data, pos)[0]
    if kind == "int64":
        if wire_type != WIRE_VARINT:
            raise ProtoDecodeError("Expected varint for an int64 field.")
        raw, _ = _read_varint(data, pos)
        return _to_signed_64(raw)
    if kind == "bool":
        if wire_type != WIRE_VARINT:
            raise ProtoDecodeError("Expected varint for a bool field.")
        raw, _ = _read_varint(data, pos)
        return bool(raw)
    if kind == "string":
        if wire_type != WIRE_LENGTH:
            raise ProtoDecodeError("Expected length-delimited for a string field.")
        length, start = _read_varint(data, pos)
        _require(data, start, length)
        return data[start:start + length].decode("utf-8", errors="replace")
    raise ProtoDecodeError(f"Unknown scalar kind {kind}.")


def _sub_bytes(data: bytes, pos: int, wire_type: int) -> bytes:
    if wire_type != WIRE_LENGTH:
        raise ProtoDecodeError("Expected length-delimited for a message field.")
    length, start = _read_varint(data, pos)
    _require(data, start, length)
    return data[start:start + length]


def _decode_enum(name: str, data: bytes, pos: int, wire_type: int) -> str | int:
    if wire_type != WIRE_VARINT:
        raise ProtoDecodeError("Expected varint for an enum field.")
    raw, _ = _read_varint(data, pos)
    # An unrecognised enum number is kept as the number, per proto3 semantics.
    return ENUMS.get(name, {}).get(raw, raw)


def _decode_map_entry(value_kind: str, payload: bytes) -> tuple[str, Any]:
    """A proto3 map entry is a message with key=1 and value=2."""
    key: str = ""
    value: Any = None
    for number, wire_type, pos in _iter_fields(payload):
        if number == 1:
            key = _decode_scalar("string", payload, pos, wire_type)
        elif number == 2:
            if value_kind.startswith("msg:"):
                value = decode_message(value_kind[4:], _sub_bytes(payload, pos, wire_type))
            elif value_kind.startswith("enum:"):
                value = _decode_enum(value_kind[5:], payload, pos, wire_type)
            else:
                value = _decode_scalar(value_kind, payload, pos, wire_type)
    return key, value


def decode_message(message: str, payload: bytes) -> dict[str, Any]:
    """Decode `payload` as `message`, returning only fields present on the wire."""
    schema = SCHEMA.get(message)
    if schema is None:
        raise ProtoDecodeError(f"Unknown message type {message}.")
    result: dict[str, Any] = {}

    for number, wire_type, pos in _iter_fields(payload):
        spec = schema.get(number)
        if spec is None:
            continue  # Forward compatibility: additive schema changes are safe.
        name, kind, repeated = spec

        if kind.startswith("map:"):
            key, value = _decode_map_entry(kind[4:], _sub_bytes(payload, pos, wire_type))
            result.setdefault(name, {})[key] = value
            continue

        if kind.startswith("msg:"):
            value = decode_message(kind[4:], _sub_bytes(payload, pos, wire_type))
        elif kind.startswith("enum:"):
            value = _decode_enum(kind[5:], payload, pos, wire_type)
        else:
            value = _decode_scalar(kind, payload, pos, wire_type)

        if repeated:
            result.setdefault(name, []).append(value)
        else:
            # Proto3: a repeated tag for a singular field means last-one-wins.
            result[name] = value

    return result


def decode_feed_response(payload: bytes) -> dict[str, Any]:
    """Decode one binary WebSocket frame from the V3 market data feed."""
    if not payload:
        raise ProtoDecodeError("Empty feed frame.")
    return decode_message("FeedResponse", payload)
