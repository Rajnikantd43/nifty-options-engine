import csv
import random
from datetime import datetime, timedelta

import pytest

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research import chart_signal_study as study
from research.chart_research_adapter import ResearchAnchor, ResearchChartEvent

DAY = "2025-03-03"
START = datetime(2025, 3, 3, 9, 15, tzinfo=IST)


def candles(seed: int, count: int = 75):
    rng, price, out = random.Random(seed), 22000.0, []
    for i in range(count):
        drift = 8 * rng.random() - 3.5 if (i // 15) % 2 == 0 else -(8 * rng.random() - 3.5)
        o, c = price, price + drift * 2
        out.append(Candle(study.INSTRUMENT, START + timedelta(minutes=5 * i), 5, o,
                          max(o, c) + 2 * rng.random(), min(o, c) - 2 * rng.random(), c,
                          volume=0, closed=True))
        price = c
    return out


def keys(signals):
    return [(s.kind, s.direction, s.available_at, s.event_id) for s in signals]


def test_signals_use_no_bars_after_the_cut_and_match_prefix_replay():
    nonempty = 0
    for seed in range(6):
        bars = candles(seed)
        for cut in (40, 55, 70):
            as_of = bars[cut - 1].start + timedelta(minutes=5)
            replay = day_prefix = study.day_signals(DAY, bars[:cut])
            full_cut = study.day_signals(DAY, bars, as_of=as_of)
            assert keys(replay) == keys(full_cut)
            assert all(s.available_at <= as_of for s in day_prefix)
            nonempty += bool(day_prefix)
    assert nonempty, "fixture produced no signals; test would be vacuous"


def test_mutating_future_bars_cannot_change_earlier_signals():
    bars = candles(2)
    cut = 50
    altered = bars[:cut] + [Candle(c.instrument_key, c.start, 5, c.open + 500, c.high + 600,
                                   c.low + 400, c.close + 500, volume=0, closed=True)
                            for c in bars[cut:]]
    as_of = bars[cut - 1].start + timedelta(minutes=5)
    assert keys(study.day_signals(DAY, bars, as_of=as_of)) == \
        keys(study.day_signals(DAY, altered, as_of=as_of))


def _event(event_type, direction, role="x"):
    stamp = START + timedelta(minutes=60)
    return ResearchChartEvent(
        snapshot_id="s", event_id="e", feature_version="v", instrument="i", timeframe="5m",
        origin_timestamp=stamp, confirmation_timestamp=stamp, availability_timestamp=stamp,
        category="c", event_type=event_type, direction=direction, regime_context=None,
        anchors=(ResearchAnchor(role, stamp, 1.0),), invalidation_rule=(),
        quality_flags=(), evidence_provenance=())


@pytest.mark.parametrize("event,expected", [
    (_event("BOS", 1), 1), (_event("CHOCH", -1), -1),
    (_event("FAILED_BREAKOUT", 1), -1), (_event("FAILED_BREAKOUT", -1), 1),
    (_event("liquidity_sweep", None, "HIGH_REJECTION"), -1),
    (_event("liquidity_sweep", None, "LOW_REJECTION"), 1),
    (_event("liquidity_sweep", None, "unknown"), None), (_event("BOS", None), None)])
def test_direction_mapping_never_guesses(event, expected):
    assert study._direction(event) == expected


def test_incomplete_sessions_are_dropped_not_repaired(tmp_path, monkeypatch):
    (tmp_path / "index").mkdir()
    bars = candles(1)
    with open(tmp_path / "index" / "NIFTY_5m_2025-03.csv", "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close"])
        for c in bars:
            writer.writerow([c.start.isoformat(), c.open, c.high, c.low, c.close])
        for c in bars[:-1]:  # next day missing its last bar
            stamp = (c.start + timedelta(days=1)).isoformat()
            writer.writerow([stamp, c.open, c.high, c.low, c.close])
    monkeypatch.setattr(study, "HISTORY_DIR", tmp_path)
    assert list(study.load_index_days("2025-03-01", "2025-03-31")) == [DAY]


def test_futures_confirmation_missing_data_is_unavailable_not_zero(tmp_path):
    assert study.futures_confirmation(DAY, START + timedelta(minutes=60), 1, root=tmp_path) == "UNAVAILABLE"
    path = tmp_path / "NIFTY_FUT_2025-03-27.csv"
    path.write_text("timestamp,open,high,low,close,volume,oi\n"
                    f"{START.isoformat()},1,1,1,100,1,1000\n", encoding="utf-8")
    study._futures.cache_clear()
    assert study.futures_confirmation(DAY, START + timedelta(minutes=60), 1, root=tmp_path) == "UNAVAILABLE"


def test_futures_confirmation_uses_only_closed_bars(tmp_path):
    path = tmp_path / "NIFTY_FUT_2025-03-27.csv"
    avail = START + timedelta(minutes=60)
    rows = ["timestamp,open,high,low,close,volume,oi"]
    for i in range(12):
        rows.append(f"{(START + timedelta(minutes=5 * i)).isoformat()},1,1,1,{100 + i},1,{1000 + 10 * i}")
    rows.append(f"{avail.isoformat()},1,1,1,9999,1,1")  # bar still forming at signal time
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    study._futures.cache_clear()
    assert study.futures_confirmation(DAY, avail, 1, root=tmp_path) == "CONFIRMED"
    assert study.futures_confirmation(DAY, avail, -1, root=tmp_path) == "UNCONFIRMED"


def _signal(minute=60):
    at = START + timedelta(minutes=minute)
    return study.Signal(DAY, "BOS", 1, at, "e", 22013.0)


def test_option_prices_use_last_closed_bar_and_include_costs():
    calls = []

    def price(expiry, kind, strike, day, clock):
        calls.append((kind, strike, clock))
        return 100.0

    net = study.price_signal(_signal(), 1, None, price=price, expiry_for=lambda d: "2025-03-06",
                             lot_size=lambda e: 75, half=lambda p: 0.25,
                             charges=lambda premium, lot, side, s: 15.0)
    assert calls == [("CE", 22000, "10:10"), ("CE", 22000, "10:40")]  # bars closing 10:15 / 10:45
    assert net == pytest.approx((-0.5 - 30.0 / 75), abs=1e-9)


@pytest.mark.parametrize("missing", ["entry", "exit"])
def test_unpriced_legs_are_skipped_not_estimated(missing):
    def price(expiry, kind, strike, day, clock):
        return None if (clock == "10:10") == (missing == "entry") else 100.0

    assert study.price_signal(_signal(), 1, None, price=price, expiry_for=lambda d: "x",
                              lot_size=lambda e: 75, half=lambda p: 0.25,
                              charges=lambda *a: 0.0) is None


def test_exit_after_last_bar_is_not_traded():
    assert study.price_signal(_signal(minute=350), 1, None, price=lambda *a: 100.0,
                              expiry_for=lambda d: "x", lot_size=lambda e: 75,
                              half=lambda p: 0.25, charges=lambda *a: 0.0) is None


def test_momentum_baseline_ignores_forming_bar():
    bars = candles(3)
    at = bars[20].start + timedelta(minutes=5)
    base = study.momentum_direction(bars, at)
    shifted = [*bars[:20], Candle(study.INSTRUMENT, bars[20].start, 5, 1, 1e6, 1, 1e6, volume=0, closed=True),
               *bars[21:]]
    assert study.momentum_direction(shifted, at - timedelta(minutes=5)) == \
        study.momentum_direction(bars, at - timedelta(minutes=5))
    assert base in (-1, 1, None)


def test_summary_keeps_missing_as_missing():
    assert study.summarize([]) == {"n": 0}
    assert study.summarize([1.0, -1.0])["n"] == 2
