"""Versioned OHLC observations; shadow only, never an entry score.

Sweeps/zones are price-action proxies, not proof of resting institutional orders.
"""
from datetime import timedelta
from app.indicators.technical import ema, rsi, macd


def analyze(candles, now):
    bars = sorted({c.start: c for c in candles if c.closed and c.interval_minutes == 5
                   and c.start + timedelta(minutes=5) <= now}.values(), key=lambda c: c.start)
    bars = bars[-300:]
    out = dict(version=1, mode='SHADOW_ONLY', as_of=now.isoformat(),
               order_flow={'status': 'UNAVAILABLE', 'reason': 'OHLC cannot identify aggressor trades or book changes'},
               liquidity_sweeps=[], fibonacci=None, fvg=[], supply_demand=[],
               candlesticks=[], chart_patterns=[])
    closes = [b.close for b in bars]
    out.update(rsi=rsi(closes), ema={str(p): ema(closes, p) for p in (9,21,50)},
               macd=dict(zip(('line','signal','histogram'), macd(closes))))
    if len(bars) < 3:
        return out
    a, b = bars[-2:]
    span = b.high-b.low
    body = abs(b.close-b.open)
    if span > 0 and body <= .1*span:
        out['candlesticks'].append('DOJI')
    if a.close < a.open and b.close > b.open and b.open <= a.close and b.close >= a.open:
        out['candlesticks'].append('BULLISH_ENGULFING')
    if a.close > a.open and b.close < b.open and b.open >= a.close and b.close <= a.open:
        out['candlesticks'].append('BEARISH_ENGULFING')
    # References exclude the current bar; only same-session contiguous context.
    today = [c for c in bars if c.start.date() == b.start.date()]
    if len(today) >= 21:
        prior = today[-21:-1]
        high, low = max(c.high for c in prior), min(c.low for c in prior)
        if b.high > high and b.close < high:
            out['liquidity_sweeps'].append({'side':'HIGH_REJECTION','level':high})
        if b.low < low and b.close > low:
            out['liquidity_sweeps'].append({'side':'LOW_REJECTION','level':low})
        if b.close > high:
            out['chart_patterns'].append('20_BAR_RANGE_BREAKOUT_UP')
        if b.close < low:
            out['chart_patterns'].append('20_BAR_RANGE_BREAKOUT_DOWN')
    for i in range(2, len(today)):
        left, middle, right = today[i-2:i+1]
        if right.start-left.start != timedelta(minutes=10):
            continue
        side = 'DEMAND' if right.low > left.high else 'SUPPLY' if right.high < left.low else None
        if side is None:
            continue
        lo, hi = (left.high,right.low) if side == 'DEMAND' else (right.high,left.low)
        later = today[i+1:]
        filled = any(c.low <= lo for c in later) if side == 'DEMAND' else any(c.high >= hi for c in later)
        if not filled:
            out['fvg'].append(dict(side=side, low=lo, high=hi, formed_at=right.start.isoformat()))
        # Displacement-origin zone: middle body >= 60% of its range.
        if abs(middle.close-middle.open) >= .6*(middle.high-middle.low) > 0:
            invalid = any(c.close < left.low for c in later) if side == 'DEMAND' else any(c.close > left.high for c in later)
            if not invalid:
                out['supply_demand'].append(dict(side=side, low=left.low, high=left.high,
                                                 confirmed_at=right.start.isoformat(), kind='OHLC_PROXY'))
    pivots = []
    # Swing objects use their candle timestamp; use confirmed local pivots here.
    for i in range(2, len(bars)-2):
        c = bars[i]
        neighbors = bars[i-2:i]+bars[i+1:i+3]
        high = all(c.high > x.high for x in neighbors)
        low = all(c.low < x.low for x in neighbors)
        if high != low:
            pivots.append((i, c.high if high else c.low, high))
    if pivots:
        end = pivots[-1]
        start = next((p for p in reversed(pivots[:-1]) if p[2] != end[2]), None)
        if start and ((end[1] > start[1]) == end[2]):
            out['fibonacci'] = dict(start=start[1], end=end[1], confirmed_at=bars[end[0]+2].start.isoformat(),
                retracements={str(r):end[1]+(start[1]-end[1])*r for r in (.382,.5,.618,.786)})
    return out
