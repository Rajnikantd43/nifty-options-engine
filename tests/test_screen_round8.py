import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research import screen_round8 as r8  # noqa: E402


def _session(date, closes):
    """Five-minute bars starting 09:15 for one session. Each bar is (stamp, o, h, l, c)."""
    minutes = [9 * 60 + 15 + 5 * k for k in range(len(closes))]
    bars = []
    for m, c in zip(minutes, closes):
        stamp = f"{date}T{m // 60:02d}:{m % 60:02d}:00+05:30"
        bars.append((stamp, c, c + 1, c - 1, c))
    return SimpleNamespace(date=date, bars=bars)


def test_higher_timeframe_bias_never_uses_the_bars_own_bucket():
    day = _session("2026-10-13", [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0])
    r8.add_extras([day])
    # 15m bucket 0 = 09:15, 09:20, 09:25. Bar 09:25 (index 2) is still inside it: no bias yet.
    assert day.bias15[2] is None
    # Bucket 0 completes at 09:30, so bar 09:30 (index 3) may use it.
    assert day.bias15[3] is not None


def test_sixty_minute_bias_is_unavailable_until_the_hour_completes():
    closes = [100.0 + k for k in range(14)]  # 09:15 .. 10:20
    day = _session("2026-10-13", closes)
    r8.add_extras([day])
    # 60m bucket 0 = 09:15..10:10 (12 bars); it completes at the 10:15 bar (index 12).
    assert all(b is None for b in day.bias60[:12])
    assert day.bias60[12] is not None


def test_adx_is_bounded_and_empty_on_first_bar():
    closes = [100.0 + 0.5 * k for k in range(60)]
    day = _session("2026-10-13", closes)
    r8.add_adx([day])
    assert day.adx[0] is None
    values = [v for v in day.adx if v is not None]
    assert values and all(0.0 <= v <= 100.0 for v in values)
    # A steady uptrend should register a strong ADX once smoothed.
    assert values[-1] > 25.0
