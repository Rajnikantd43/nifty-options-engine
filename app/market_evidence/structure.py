"""Structural features from COMPLETED 5-minute spot bars only.

Pure functions of the bar list (oldest first); nothing here keeps state, so a
restart recomputes exactly the same values. Today's features use today's bars
only; ATR, EMA and medium realised volatility may span earlier sessions.
"""

import math
import statistics
from datetime import date

from app.market_evidence.models import Obs, missing, ok, ratio


def split_sessions(bars, today: date):
    """(previous session bars, today's bars). Invalid bars are dropped and counted by the caller."""
    by_day = {}
    for bar in bars:
        by_day.setdefault(bar.start.date(), []).append(bar)
    today_bars = by_day.get(today, [])
    earlier = sorted(d for d in by_day if d < today)
    previous = by_day[earlier[-1]] if earlier else []
    return previous, today_bars


def true_ranges(bars):
    out = []
    for i, bar in enumerate(bars):
        if i == 0:
            out.append(bar.high - bar.low)
        else:
            prev = bars[i - 1].close
            out.append(max(bar.high - bar.low, abs(bar.high - prev), abs(bar.low - prev)))
    return out


def atr(bars, n):
    if len(bars) < n + 1:
        return None
    return statistics.fmean(true_ranges(bars)[-n:])


def ema_series(closes, period):
    if len(closes) < period:
        return []
    alpha = 2.0 / (period + 1)
    value = statistics.fmean(closes[:period])          # seeded with the simple mean
    out = [value]
    for close in closes[period:]:
        value = alpha * close + (1 - alpha) * value
        out.append(value)
    return out


def efficiency_ratio(closes, n):
    """|close_t - close_t-n| / sum |close_i - close_i-1|, 0..1; None when undefined."""
    if len(closes) < n + 1:
        return None
    window = closes[-(n + 1):]
    path = sum(abs(b - a) for a, b in zip(window, window[1:]))
    if path <= 0:
        return None                                    # a flat window has no direction to measure
    return abs(window[-1] - window[0]) / path


def realised_vol(bars, n, bars_per_year):
    """Annualised percent volatility of 5m log returns within sessions (no overnight return)."""
    returns = []
    for a, b in zip(bars, bars[1:]):
        if a.start.date() == b.start.date():
            returns.append(math.log(b.close / a.close))
    if len(returns) < n:
        return None
    window = returns[-n:]
    return statistics.pstdev(window) * math.sqrt(bars_per_year) * 100.0


def compute(bars, today: date, cfg) -> dict:
    """Returns {"structure": {...}, "levels_raw": {...}, "atr": float|None, "today": [...] }."""
    previous, today_bars = split_sessions(bars, today)
    out: dict[str, Obs] = {}
    last = today_bars[-1] if today_bars else None
    close = last.close if last else None
    a = atr(bars, cfg.atr_bars)
    out["atr"] = ok(a, "spot 5m") if a is not None else missing("fewer than atr_bars+1 completed bars")

    # A. Opening range (today's first opening_range_minutes)
    or_bars_n = max(1, cfg.opening_range_minutes // 5)
    orh = orl = None
    # The range must be built from the actual opening bars (09:15, 09:20, ...): a
    # missing 09:15 bar must not silently shift it to later candles.
    expected = [9 * 60 + 15 + 5 * i for i in range(or_bars_n)]           # minutes after midnight
    opening_ok = (len(today_bars) >= or_bars_n and
                  [b.start.hour * 60 + b.start.minute for b in today_bars[:or_bars_n]] == expected)
    if opening_ok:
        or_bars = today_bars[:or_bars_n]
        orh, orl = max(b.high for b in or_bars), min(b.low for b in or_bars)
        out["opening_range_high"], out["opening_range_low"] = ok(orh), ok(orl)
        out["distance_to_or_high"], out["distance_to_or_low"] = ok(close - orh), ok(close - orl)
        direction, age = "NONE", None
        for i, bar in enumerate(today_bars[or_bars_n:]):
            if bar.close > orh or bar.close < orl:
                direction = "UP" if bar.close > orh else "DOWN"
                age = len(today_bars) - or_bars_n - 1 - i
                break
        out["or_break_direction"] = ok(direction)
        out["or_break_age_bars"] = ok(age) if age is not None else missing("no break yet")
    else:
        why = ("opening range not complete" if len(today_bars) < or_bars_n
               else "an opening bar (from 09:15) is missing")
        for name in ("opening_range_high", "opening_range_low", "distance_to_or_high",
                     "distance_to_or_low", "or_break_direction", "or_break_age_bars"):
            out[name] = missing(why)

    # B/C. Previous-day levels and standard pivots
    if previous:
        h, l, c = max(b.high for b in previous), min(b.low for b in previous), previous[-1].close
        p = (h + l + c) / 3.0
        pivots = {"pivot_p": p, "pivot_r1": 2 * p - l, "pivot_s1": 2 * p - h,
                  "pivot_r2": p + (h - l), "pivot_s2": p - (h - l)}
        for name, value in (("pdh", h), ("pdl", l), ("prev_close", c), *pivots.items()):
            out[name] = ok(value, "previous session bars")
            if close is not None:
                out[f"{name}_distance"] = ok(close - value)
                out[f"{name}_side"] = ok("ABOVE" if close > value else "BELOW" if close < value else "AT")
    else:
        for name in ("pdh", "pdl", "prev_close", "pivot_p", "pivot_r1", "pivot_s1", "pivot_r2", "pivot_s2"):
            out[name] = missing("no previous session in the bar history")

    # D. EMA context (all completed bars; EMA crossovers are NOT entries)
    closes = [b.close for b in bars]
    fast, slow = ema_series(closes, cfg.ema_fast), ema_series(closes, cfg.ema_slow)
    k = cfg.ema_slope_bars
    if close is not None and len(fast) > k and len(slow) > k:
        out["ema20"], out["ema50"] = ok(fast[-1]), ok(slow[-1])
        out["price_vs_ema20"], out["price_vs_ema50"] = ok(close - fast[-1]), ok(close - slow[-1])
        s20, s50 = (fast[-1] - fast[-1 - k]) / k, (slow[-1] - slow[-1 - k]) / k
        out["ema20_slope"], out["ema50_slope"] = ok(s20), ok(s50)
        out["ema20_slope_atr"] = ok(ratio(s20, a)) if ratio(s20, a) is not None else missing("ATR unavailable")
        alignment = ("BULLISH" if close > fast[-1] > slow[-1] else
                     "BEARISH" if close < fast[-1] < slow[-1] else "MIXED")
        out["ema_alignment"] = ok(alignment)
    else:
        for name in ("ema20", "ema50", "price_vs_ema20", "price_vs_ema50", "ema20_slope",
                     "ema50_slope", "ema20_slope_atr", "ema_alignment"):
            out[name] = missing(f"fewer than {cfg.ema_slow + k} completed bars")

    # E. Trend efficiency (today's bars only: an overnight gap is not intraday trend)
    er = efficiency_ratio([b.close for b in today_bars], cfg.efficiency_bars)
    out["trend_efficiency"] = ok(er) if er is not None else missing("not enough bars today, or flat window")

    # F. Range expansion and realised volatility
    if last is not None and len(bars) >= cfg.range_median_bars:
        median = statistics.median(b.high - b.low for b in bars[-cfg.range_median_bars:])
        value = ratio(last.high - last.low, median)
        out["range_expansion"] = ok(value) if value is not None else missing("zero median range")
    else:
        out["range_expansion"] = missing("not enough bars")
    for name, n in (("rv_short", cfg.rv_short_bars), ("rv_medium", cfg.rv_medium_bars)):
        value = realised_vol(bars, n, cfg.bars_per_year)
        out[name] = ok(value, f"{n} x 5m returns, annualised %") if value is not None else missing("not enough returns")

    # Regime label (descriptive): one vote family in the scorer, never three.
    regime = "UNKNOWN"
    if out["trend_efficiency"].ok and out["ema_alignment"].ok:
        if er >= cfg.trend_er_min and out["ema_alignment"].value == "BULLISH" and out["ema20_slope"].value > 0:
            regime = "TRENDING_UP"
        elif er >= cfg.trend_er_min and out["ema_alignment"].value == "BEARISH" and out["ema20_slope"].value < 0:
            regime = "TRENDING_DOWN"
        elif er <= cfg.range_er_max:
            regime = "RANGING"
        else:
            regime = "MIXED"
    out["regime"] = ok(regime) if regime != "UNKNOWN" else missing("trend efficiency or EMA unavailable")
    return {"features": out, "atr": a, "today": today_bars, "previous": previous,
            "or": (orh, orl) if orh is not None else None}
