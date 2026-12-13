"""Bounded prior-session facts for AI review; no training or future-day data."""
from collections import defaultdict

from app.indicators.technical import regular_session_bar
from app.utils.time_utils import require_aware


def summarize(candles, as_of, sessions=10):
    grouped = defaultdict(dict)
    as_of = require_aware(as_of)
    for candle in candles:
        start = require_aware(candle.start)
        if regular_session_bar(candle) and start.date() < as_of.date():
            grouped[start.date()][start] = candle
    days = []
    for day in sorted(grouped)[-sessions:]:
        bars = sorted(grouped[day].values(), key=lambda c: c.start)
        first, last = bars[0], bars[-1]
        days.append({
            'date': day.isoformat(), 'observed_bars': len(bars),
            'first_bar': first.start.isoformat(), 'last_bar': last.start.isoformat(),
            'open': round(first.open, 2), 'high': round(max(c.high for c in bars), 2),
            'low': round(min(c.low for c in bars), 2), 'close': round(last.close, 2),
            'observed_return_percent': round((last.close / first.open - 1) * 100, 3) if first.open else None,
        })
    closes = [day['close'] for day in days]
    trend = 'INSUFFICIENT_HISTORY'
    if len(closes) >= 3:
        trend = 'RISING_CLOSES' if closes[-1] > closes[0] else 'FALLING_CLOSES' if closes[-1] < closes[0] else 'FLAT_CLOSES'
    return {'as_of': as_of.isoformat(), 'source': 'broker historical closed candles',
            'sessions': days, 'close_trend': trend,
            'note': 'Observed bars may not cover a complete session. Historical context is not a prediction or learned model parameter.'}
