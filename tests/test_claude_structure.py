import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import claude_structure as cs  # noqa: E402


def _bar(minute, o, h, l, c, day="2026-10-15"):
    start = datetime.fromisoformat(f"{day}T09:15:00") + timedelta(minutes=minute)
    return cs.Bar(start, o, h, l, c)


def test_swing_high_needs_k_bars_on_each_side_and_is_known_late():
    closes = [100, 101, 102, 110, 102, 101, 100]
    bars = [_bar(5 * i, c - 1, c + 1, c - 2, c) for i, c in enumerate(closes)]
    sw = cs.swings(bars, k=3)
    highs = [s for s in sw if s["kind"] == "H"]
    assert len(highs) == 1
    assert highs[0]["i"] == 3
    assert highs[0]["known_at"] == 6  # confirmed only after 3 bars on the right


def test_bull_fvg_detected_and_filled_when_price_returns():
    bars = [
        _bar(0, 100, 101, 99, 100.5),
        _bar(5, 101, 110, 100.5, 109),   # impulse, leaves a gap above bar 0's high
        _bar(10, 109, 112, 108, 111),    # low 108 > high 101 + 5
        _bar(15, 111, 112, 100.5, 101),  # trades back through zone bottom (101)
    ]
    f = cs.fvgs(bars, min_gap=5.0)
    bull = [x for x in f if x["kind"] == "bull"]
    assert len(bull) == 1
    assert bull[0]["zone"] == (101, 108)
    assert bull[0]["status"] == "filled"


def test_open_fvg_stays_open_while_price_holds_above_it():
    bars = [
        _bar(0, 100, 101, 99, 100.5),
        _bar(5, 101, 110, 100.5, 109),
        _bar(10, 109, 112, 108, 111),
        _bar(15, 111, 115, 110, 114),
    ]
    bull = [x for x in cs.fvgs(bars, min_gap=5.0) if x["kind"] == "bull"]
    assert bull and bull[0]["status"] == "open"


def test_resample_anchors_at_0915_and_completes_buckets():
    bars = [_bar(5 * i, 100 + i, 101 + i, 99 + i, 100.5 + i) for i in range(6)]  # 09:15-09:40
    fifteen = cs.resample(bars, 15)
    assert [b.start.strftime("%H:%M") for b in fifteen] == ["09:15", "09:30"]
    assert fifteen[0].o == 100 and fifteen[0].c == 102.5  # bucket of 09:15, 09:20, 09:25


def test_fib_levels_for_an_up_leg():
    bars = [_bar(5 * i, 100, 101, 99, 100) for i in range(12)]
    sw = [
        {"kind": "L", "i": 2, "price": 100.0, "time": bars[2].start, "known_at": 5},
        {"kind": "H", "i": 8, "price": 120.0, "time": bars[8].start, "known_at": 11},
    ]
    fib = cs.fib_levels(bars, sw)
    assert fib["direction"] == "up"
    assert fib["retracement"][0.5] == 110.0
    assert fib["extension"][1.272] == 125.44


def test_supply_demand_zone_marked_tested_on_return():
    bars = [_bar(0, 100, 101, 99, 100), _bar(5, 100, 115, 99.5, 114), _bar(10, 114, 116, 112, 115),
            _bar(15, 115, 116, 100, 100.5)]
    sd = cs.supply_demand(bars, [2.0] * len(bars))
    assert sd and sd[0]["kind"] == "demand"
    assert sd[0]["status"] == "tested"
