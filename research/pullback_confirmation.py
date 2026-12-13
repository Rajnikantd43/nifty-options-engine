"""Offline price-pattern screen, not an execution or profitability model.

Input bars must be contiguous closed five-minute bars; evaluate only as of receipt.
No indicators, outcomes, network calls or production imports are used.
"""
from datetime import datetime, timedelta
from math import isfinite


def screen(bars, as_of: datetime):
    """Four-bar trend, two-bar retracement, one-bar recovery; mirrored for PUT.

    Returns a candidate only, never an instruction to trade. Timestamps mark
    bar start. Receipt must be known, timezone-aware and no later than as_of.
    """
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if len(bars) < 7:
        return None
    window = bars[-7:]
    starts = []
    for bar in window:
        start, receipt = bar["start"], bar["received_at"]
        if start.tzinfo is None or receipt.tzinfo is None:
            raise ValueError("bar times must be timezone-aware")
        if not bar.get("closed") or start + timedelta(minutes=5) > receipt or receipt > as_of:
            return None
        if start.date() != as_of.date() or not ("09:15" <= start.strftime("%H:%M") < "15:30"):
            return None
        values = [bar[k] for k in ("open", "high", "low", "close")]
        if not all(isfinite(v) and v > 0 for v in values):
            return None
        if not bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]:
            return None
        starts.append(start)
    if any(b-a != timedelta(minutes=5) for a,b in zip(starts, starts[1:])):
        return None
    if as_of - window[-1]["received_at"] > timedelta(seconds=60):
        return None
    if as_of - (starts[-1] + timedelta(minutes=5)) > timedelta(seconds=60):
        return None
    closes = [b["close"] for b in window]
    for direction, sign in (("CALL", 1), ("PUT", -1)):
        trend = all(sign*(closes[i+1]-closes[i]) > 0 for i in range(3))
        pullback = all(sign*(closes[i+1]-closes[i]) < 0 for i in (3,4))
        level = max(b["high"] for b in window[4:6]) if sign == 1 else min(b["low"] for b in window[4:6])
        recovered = sign*(closes[6]-level) > 0
        intact = min(b["low"] for b in window[4:]) > window[0]["low"] if sign == 1 else max(b["high"] for b in window[4:]) < window[0]["high"]
        if trend and pullback and recovered and intact:
            return {"direction": direction, "available_at": as_of.isoformat(),
                    "confirmation_level": level, "mode": "RESEARCH_ONLY",
                    "invalidation": min(b["low"] for b in window[4:]) if sign == 1 else max(b["high"] for b in window[4:])}
    return None
