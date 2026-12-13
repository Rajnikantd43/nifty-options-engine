"""research/regime_study.py helpers (VX1/ER1, pre-registered 2026-10-17)."""

import math

import pytest


def test_regime_study_signed_efficiency_uses_only_bars_closed_before_entry():
    from types import SimpleNamespace
    from research import regime_study as rs
    assert rs._minus5("10:35") == "10:30" and rs._minus5("10:00") == "09:55"
    bars = [("2026-01-05T09:15:00+05:30", 100, 101, 99, 101), ("2026-01-05T09:20:00+05:30", 101, 103, 100, 103),
            ("2026-01-05T09:25:00+05:30", 103, 104, 101, 102), ("2026-01-05T09:30:00+05:30", 102, 120, 101, 120)]
    day = SimpleNamespace(date="2026-01-05", bars=bars)
    # entry at 09:35 sees bars starting <= 09:30? no: opened 09:35 -> bars starting <= 09:30 closed by 09:35
    s = rs.signed_efficiency(day, "09:35", "CALL")
    assert s == pytest.approx((120 - 100) / (1 + 2 + 1 + 18))
    assert rs.signed_efficiency(day, "09:30", "CALL") == pytest.approx((102 - 100) / (1 + 2 + 1))   # 09:30 bar excluded
    assert rs.signed_efficiency(day, "09:30", "PUT") == pytest.approx(-(102 - 100) / 4)
    assert rs.signed_efficiency(day, "09:25", "CALL") is None                                         # < 3 bars


def test_regime_study_vx1_target_uses_the_bar_60_minutes_ahead():
    from types import SimpleNamespace
    from research import regime_study as rs
    t0 = 10 * 60 + 15 - 12 * 5                      # first bar 09:15
    bars = []
    for i in range(75):
        minute = 9 * 60 + 15 + 5 * i
        bars.append((f"2025-01-06T{minute // 60:02d}:{minute % 60:02d}:00+05:30", 0, 0, 0, 100.0 * (1.001 ** i)))
    day = SimpleNamespace(date="2025-01-06", bars=bars)
    vix = {"2025-01-06": [(b[0], 0, 0, 0, 14.0) for b in bars]}
    rows, skipped = rs.vx1_rows([day], vix)
    assert rows[0]["clock"] == "10:15" and rows[-1]["clock"] == "14:05" and not skipped
    iv = 14.0 / 100 / math.sqrt(252 * 75)
    assert rows[0]["y"] == pytest.approx(abs(12 * math.log(1.001)) / (iv * math.sqrt(12)))
    assert rows[0]["x"] == pytest.approx(math.log(1.001) / iv)
    assert t0 == 9 * 60 + 15
