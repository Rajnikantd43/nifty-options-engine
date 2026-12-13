"""Protobuf decoding tests.

The encoder here is written independently from the protobuf wire-format spec
rather than by reusing the decoder's tables, so a shared misreading of the spec
cannot make a round-trip test pass vacuously. Several cases also assert against
hand-computed byte strings.
"""

import struct

import pytest

from app.broker.proto_decode import (
    ProtoDecodeError, decode_feed_response, decode_message,
)
from app.market_data.normalize import (
    segment_statuses, tick_from_feed, ticks_from_response,
)


# ------------------------------------------------------- independent encoder

def varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def tag(number: int, wire_type: int) -> bytes:
    return varint((number << 3) | wire_type)


def f64(number: int, value: float) -> bytes:
    return tag(number, 1) + struct.pack("<d", value)


def vint(number: int, value: int) -> bytes:
    return tag(number, 0) + varint(value)


def text(number: int, value: str) -> bytes:
    raw = value.encode("utf-8")
    return tag(number, 2) + varint(len(raw)) + raw


def sub(number: int, payload: bytes) -> bytes:
    return tag(number, 2) + varint(len(payload)) + payload


def map_entry(number: int, key: str, body: bytes) -> bytes:
    """A proto3 map entry: a submessage with key=field 1 and value=field 2."""
    return sub(number, text(1, key) + sub(2, body))


def map_entry_enum(number: int, key: str, value: int) -> bytes:
    """Map entry whose value is an enum, so field 2 is a varint."""
    return sub(number, text(1, key) + vint(2, value))


# ------------------------------------------------------------------ primitives

def test_varint_encoding_matches_specification():
    assert varint(0) == b"\x00"
    assert varint(1) == b"\x01"
    assert varint(127) == b"\x7f"
    assert varint(128) == b"\x80\x01"
    assert varint(300) == b"\xac\x02"


def test_decodes_hand_built_bytes():
    # Field 1, wire type 1 (fixed64) => tag byte 0x09, then the IEEE-754 double.
    payload = b"\x09" + struct.pack("<d", 24875.5) + b"\x10" + varint(1759000000000)
    result = decode_message("LTPC", payload)
    assert result["ltp"] == pytest.approx(24875.5)
    assert result["ltt"] == 1759000000000


def test_absent_fields_stay_absent_rather_than_becoming_zero():
    """The core reason for a custom decoder: no fabricated zeros."""
    result = decode_message("LTPC", f64(1, 100.0))
    assert result == {"ltp": 100.0}
    assert "cp" not in result and "ltq" not in result


def test_unknown_field_numbers_are_ignored_for_forward_compatibility():
    payload = f64(1, 55.0) + vint(99, 12345) + text(98, "future field")
    assert decode_message("LTPC", payload)["ltp"] == pytest.approx(55.0)


def test_negative_int64_round_trips():
    assert decode_message("OHLC", vint(7, -1500))["ts"] == -1500


@pytest.mark.parametrize("payload", [
    b"\x08",                      # truncated varint
    b"\x09\x00\x00",              # truncated fixed64
    b"\x0a\x10ab",                # length prefix longer than the buffer
    b"\x00",                      # field number 0
    b"\x0b",                      # group start, removed in proto3
])
def test_malformed_payloads_raise_rather_than_returning_garbage(payload):
    with pytest.raises(ProtoDecodeError):
        decode_message("LTPC", payload)


def test_empty_frame_is_rejected():
    with pytest.raises(ProtoDecodeError):
        decode_feed_response(b"")


def test_unknown_message_type_is_rejected():
    with pytest.raises(ProtoDecodeError):
        decode_message("NoSuchMessage", b"")


def test_wrong_wire_type_for_a_double_is_rejected():
    with pytest.raises(ProtoDecodeError):
        decode_message("LTPC", vint(1, 5))


# -------------------------------------------------------------- nested messages

def index_feed_bytes(ltp: float, close: float, ltt: int = 1759000000000) -> bytes:
    ltpc = f64(1, ltp) + vint(2, ltt) + vint(3, 0) + f64(4, close)
    index_ff = sub(1, ltpc)
    full_feed = sub(2, index_ff)      # FullFeed.indexFF
    return sub(2, full_feed)          # Feed.fullFeed


def option_feed_bytes(ltp: float, oi: float, iv: float, bid: float, ask: float,
                      volume: int, delta: float) -> bytes:
    ltpc = f64(1, ltp) + vint(2, 1759000000000) + f64(4, ltp * 0.9)
    depth = vint(1, 1200) + f64(2, bid) + vint(3, 900) + f64(4, ask)
    greeks = f64(1, delta) + f64(2, -6.5) + f64(3, 0.0003) + f64(4, 4.2) + f64(5, 0.1)
    body = sub(1, ltpc) + sub(2, depth) + sub(3, greeks) + vint(4, volume) + f64(5, oi) + f64(6, iv)
    return sub(3, body)               # Feed.firstLevelWithGreeks


def test_index_full_feed_decodes_through_the_oneof_chain():
    feed = decode_message("Feed", index_feed_bytes(24875.25, 24800.0))
    index = feed["fullFeed"]["indexFF"]
    assert index["ltpc"]["ltp"] == pytest.approx(24875.25)
    assert index["ltpc"]["cp"] == pytest.approx(24800.0)


def test_feed_response_map_and_enum_decode():
    payload = (
        vint(1, 1)                                    # type = live_feed
        + map_entry(2, "NSE_INDEX|Nifty 50", index_feed_bytes(24875.0, 24800.0))
        + vint(3, 1759000000000)
    )
    result = decode_feed_response(payload)
    assert result["type"] == "live_feed"
    assert result["currentTs"] == 1759000000000
    assert "NSE_INDEX|Nifty 50" in result["feeds"]


def test_market_info_enum_map_decodes_to_names():
    info = map_entry_enum(1, "NSE_EQ", 2)   # MarketStatus.NORMAL_OPEN
    payload = vint(1, 2) + sub(4, info)
    result = decode_feed_response(payload)
    assert result["type"] == "market_info"
    assert segment_statuses(result) == {"NSE_EQ": "NORMAL_OPEN"}


def test_unrecognised_enum_value_is_preserved_as_a_number():
    assert decode_message("Feed", vint(4, 77))["requestMode"] == 77


def test_repeated_market_level_quotes_accumulate_in_order():
    quotes = b"".join(
        sub(1, vint(1, 100 * index) + f64(2, 10.0 + index) + vint(3, 50) + f64(4, 11.0 + index))
        for index in range(1, 6)
    )
    result = decode_message("MarketLevel", quotes)
    assert len(result["bidAskQuote"]) == 5
    assert result["bidAskQuote"][0]["bidP"] == pytest.approx(11.0)
    assert result["bidAskQuote"][4]["bidP"] == pytest.approx(15.0)


def test_double_value_wrapper_for_iep():
    payload = f64(1, 20.0) + sub(5, f64(1, 24901.5))
    assert decode_message("LTPC", payload)["iep"]["value"] == pytest.approx(24901.5)


# ------------------------------------------------------------- normalisation

def test_index_tick_reports_no_volume_or_open_interest():
    """NSE indices are not traded: volume must be None, never 0."""
    feed = decode_message("Feed", index_feed_bytes(24875.0, 24800.0))
    tick = tick_from_feed("NSE_INDEX|Nifty 50", feed)
    assert tick is not None
    assert tick.last_price == pytest.approx(24875.0)
    assert tick.volume_today is None
    assert tick.open_interest is None
    assert tick.change == pytest.approx(75.0)
    assert tick.change_percent == pytest.approx(75.0 / 24800.0 * 100.0)


def test_option_tick_carries_greeks_depth_and_open_interest():
    feed = decode_message("Feed", option_feed_bytes(
        ltp=142.5, oi=1_250_000, iv=13.8, bid=142.0, ask=143.0,
        volume=987_654, delta=0.52))
    tick = tick_from_feed("NSE_FO|12345", feed)
    assert tick is not None
    assert tick.open_interest == pytest.approx(1_250_000)
    assert tick.implied_volatility == pytest.approx(13.8)
    assert tick.bid_price == pytest.approx(142.0)
    assert tick.ask_price == pytest.approx(143.0)
    assert tick.volume_today == 987_654
    assert tick.delta == pytest.approx(0.52)
    assert tick.theta == pytest.approx(-6.5)


def test_ltpc_only_mode_normalises():
    feed = decode_message("Feed", sub(1, f64(1, 24800.0) + f64(4, 24750.0)))
    tick = tick_from_feed("NSE_INDEX|Nifty 50", feed)
    assert tick is not None and tick.last_price == pytest.approx(24800.0)


def test_frame_without_a_last_price_yields_no_tick():
    """A market_info or pre-open frame must not become a phantom tick."""
    feed = decode_message("Feed", sub(1, f64(4, 24750.0)))
    assert tick_from_feed("NSE_INDEX|Nifty 50", feed) is None


def test_zero_or_negative_prices_are_treated_as_absent():
    feed = decode_message("Feed", sub(1, f64(1, 0.0) + f64(4, 24750.0)))
    assert tick_from_feed("NSE_INDEX|Nifty 50", feed) is None


def test_ticks_from_response_handles_several_instruments():
    payload = (
        vint(1, 1)
        + map_entry(2, "NSE_INDEX|Nifty 50", index_feed_bytes(24875.0, 24800.0))
        + map_entry(2, "NSE_INDEX|India VIX", index_feed_bytes(12.4, 12.1))
    )
    ticks = ticks_from_response(decode_feed_response(payload))
    assert {tick.instrument_key for tick in ticks} == {
        "NSE_INDEX|Nifty 50", "NSE_INDEX|India VIX"}


def test_ticks_from_response_tolerates_a_missing_feeds_map():
    assert ticks_from_response({"type": "market_info"}) == []


def test_tick_timestamp_comes_from_last_traded_time_in_ist():
    feed = decode_message("Feed", index_feed_bytes(24875.0, 24800.0, ltt=1759000000000))
    tick = tick_from_feed("NSE_INDEX|Nifty 50", feed)
    assert tick is not None
    assert str(tick.timestamp.tzinfo) == "Asia/Kolkata"
    assert tick.timestamp.utcoffset().total_seconds() == 19800
