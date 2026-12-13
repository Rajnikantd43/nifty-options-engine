from dataclasses import replace
from datetime import datetime, timedelta
import json
import threading
from unittest.mock import Mock

import pytest

from app.config.settings import Settings
from app.market_data.gift_nifty import KEY, GiftNiftyService, closed_bars, quote_value
from app.utils.time_utils import IST
from tests.conftest import ist

# Inside the opening window, where GIFT movement metrics are reported.
NOW = ist(9, 30)
DAY = (NOW - timedelta(days=3)).date()


def row(start, price=22000):
    return [start.isoformat(), price, price + 5, price - 5, price, 0]


def quote(**changes):
    value = dict(instrument_token=KEY, last_price=22100,
                 last_trade_time=str(int((NOW - timedelta(seconds=60)).timestamp() * 1000)))
    value.update(changes)
    return {"GLOBAL_INDEX:SGX NIFTY": value}


def service():
    client = Mock()
    client.gift_quote.return_value = quote()
    def candles(day=None):
        if day:
            return [row(datetime.combine(day, datetime.min.time(), IST).replace(hour=15, minute=25))]
        return [row(NOW - timedelta(minutes=25 - n*5), 22000 + 10*n) for n in range(4)]
    client.gift_candles.side_effect = candles
    value = GiftNiftyService(Settings(gift_enabled=True), client, lambda: NOW)
    value.set_reference_day(DAY)
    return value


def test_valid_quote_and_contiguous_momentum_and_prior_close():
    gift = service()
    gift.refresh()
    result = gift.snapshot(NOW)
    assert result["status"] == "AVAILABLE"
    assert result["session_phase"] == "OPENING"
    assert result["momentum"]["direction"] == "UP"
    assert result["momentum"]["change_points"] == 30
    assert result["since_prior_indian_close"]["change_points"] == 100
    assert result["since_prior_indian_close"]["reference_time"].startswith(DAY.isoformat())
    assert result["nifty_alignment"]["status"] == "UNAVAILABLE"


@pytest.mark.parametrize("changes", [{"last_price": 0}, {"last_price": float("nan")},
    {"last_price": True}, {"last_trade_time": "bad"}, {"last_trade_time": None},
    {"last_trade_time": (NOW + timedelta(seconds=1)).timestamp()*1000}])
def test_rejects_bad_quote(changes):
    with pytest.raises((ValueError, TypeError)):
        quote_value(quote(**changes), NOW)


def test_unknown_instrument_is_not_used():
    with pytest.raises(ValueError):
        quote_value({"OTHER": {"instrument_token": "OTHER", "last_price": 1}}, NOW)


def test_stale_and_not_yet_observed_never_expose_direction():
    gift = service()
    gift.refresh()
    for when, status in ((NOW - timedelta(seconds=1), "NOT_YET_OBSERVED"),
                         (NOW + timedelta(minutes=6), "STALE")):
        result = gift.snapshot(when)
        assert result["status"] == status
        assert "price" not in result
        assert result["momentum"]["status"] == "UNAVAILABLE"


def test_old_quote_cannot_be_made_fresh_by_fetching_again():
    gift = service()
    gift.client.gift_quote.return_value = quote(last_trade_time=(NOW-timedelta(minutes=10)).timestamp()*1000)
    gift.refresh()
    assert gift.snapshot(NOW)["status"] == "STALE"


def test_only_closed_conservative_bars_and_no_conflicting_duplicates():
    valid = row(NOW - timedelta(minutes=10))
    rows = [valid, valid, row(NOW - timedelta(minutes=5)), row(NOW),
            row(NOW - timedelta(minutes=20), -5), row(NOW - timedelta(minutes=30, seconds=1))]
    assert len(closed_bars(rows, NOW)) == 1
    rows += [row(NOW - timedelta(minutes=10), 23000)]
    assert closed_bars(rows, NOW) == []


def test_gap_in_momentum_bars_is_unavailable():
    gift = service()
    gift.client.gift_candles.side_effect = lambda day=None: [
        row(NOW-timedelta(minutes=m)) for m in [10, 15, 25, 30]]
    gift.refresh()
    result = gift.snapshot(NOW)
    assert result["status"] == "AVAILABLE"
    assert result["momentum"]["status"] == "UNAVAILABLE"
    assert result["since_prior_indian_close"]["status"] == "UNAVAILABLE"


def test_quote_survives_candle_failure_without_invented_baseline():
    gift = service()
    gift.client.gift_candles.side_effect = RuntimeError("private-token")
    gift.refresh()
    result = gift.snapshot(NOW)
    assert result["status"] == "AVAILABLE"
    assert result["since_prior_indian_close"]["status"] == "UNAVAILABLE"
    assert result["momentum"]["status"] == "UNAVAILABLE"
    assert "private-token" not in json.dumps(result)


def test_quote_failure_removes_all_evidence_and_next_refresh_recovers():
    gift = service()
    gift.refresh()
    gift.client.gift_quote.side_effect = RuntimeError("private-token")
    gift.refresh()
    result = gift.snapshot(NOW)
    assert result["status"] == "UNAVAILABLE" and "price" not in result
    assert "private-token" not in json.dumps(result)
    gift.client.gift_quote.side_effect = None
    gift.refresh()
    assert gift.snapshot(NOW)["status"] == "AVAILABLE"


def test_reference_date_change_invalidates_old_baseline():
    gift = service()
    gift.refresh()
    gift.set_reference_day(DAY - timedelta(days=1))
    assert gift.snapshot(NOW)["since_prior_indian_close"]["status"] == "UNAVAILABLE"


def test_disabled_never_requests_data():
    gift = GiftNiftyService(Settings(), Mock())
    gift.refresh()
    gift.start()
    gift.client.gift_quote.assert_not_called()
    assert gift.snapshot(NOW)["status"] == "DISABLED"


def test_nifty_alignment_requires_matching_windows(make_candle):
    gift = service()
    gift.refresh()
    bars = [replace(make_candle(15, 100, 110, 90, 105), start=NOW-timedelta(minutes=m), close=p)
            for m, p in [(25, 110), (10, 100)]]
    result = gift.snapshot(NOW, bars)
    assert result["nifty_alignment"]["relationship"] == "DIVERGES"
    assert gift.snapshot(NOW, bars[:1])["nifty_alignment"]["status"] == "UNAVAILABLE"


def test_intraday_gift_movement_is_withheld_as_not_independent(make_candle):
    """After 09:45 GIFT just restates NIFTY late; only the price is reported."""
    later = NOW + timedelta(minutes=15)
    gift = service()
    gift.clock = lambda: later
    gift.client.gift_quote.return_value = quote(
        last_trade_time=str(int((later - timedelta(seconds=60)).timestamp() * 1000)))
    gift.refresh()
    result = gift.snapshot(later)
    assert result["status"] == "AVAILABLE" and result["price"] == 22100
    assert result["session_phase"] == "INTRADAY"
    for key in ("momentum", "since_prior_indian_close", "nifty_alignment"):
        assert result[key]["status"] == "NOT_APPLICABLE"
        assert "direction" not in result[key] and "relationship" not in result[key]


def test_slow_quote_does_not_block_snapshot_or_shutdown():
    gift = service()
    entered, release = threading.Event(), threading.Event()
    def slow():
        entered.set()
        assert release.wait(3)
        return quote()
    gift.client.gift_quote.side_effect = slow
    gift.start()
    try:
        assert entered.wait(1)
        assert gift.snapshot(NOW)["status"] == "PENDING"
        assert gift.close(timeout=0.01) is False
    finally:
        release.set()
        gift._thread.join(2)
    assert not gift._thread.is_alive()
    assert gift.close(timeout=0.01) is True


def test_context_reaches_ai_and_recorded_replay(tmp_path):
    from app.replay.recorded_inputs import encode, decode
    from app.market_data.models import AIDecision
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    engine, _, _ = make_engine(tmp_path)
    inputs = inputs_for(uptrend_candles())
    gift = service()
    gift.refresh()
    inputs.gift_context = gift.snapshot(NOW)
    encoded = encode(inputs, engine.settings, 75, AIDecision())
    restored, *_ = decode(encoded, engine.settings, inputs.closed_candles)
    assert engine.build_snapshot(restored).ai_payload()["gift_context"] == inputs.gift_context
    old = json.loads(encoded)
    del old["inputs"]["gift_context"]
    restored, *_ = decode(json.dumps(old), engine.settings, inputs.closed_candles)
    assert restored.gift_context == {}


def test_broker_adapters_only_get_correct_instrument():
    from tests.test_broker import client_for
    client, session, response = client_for({"status": "success", "data": quote()})
    client.gift_quote()
    args, kwargs = session.request.call_args
    assert args == ("GET", "https://api.upstox.com/v2/market-quote/quotes")
    assert kwargs["params"] == {"instrument_key": KEY}
    assert kwargs["timeout"] == (3, 5)
    response.json.return_value = {"status": "success", "data": {"candles": []}}
    client.gift_candles(DAY)
    args, kwargs = session.request.call_args
    assert args[0] == "GET"
    assert "GLOBAL_INDEX%7CSGX%20NIFTY/minutes/5" in args[1]
    assert args[1].endswith(f"/{DAY}/{DAY}")
