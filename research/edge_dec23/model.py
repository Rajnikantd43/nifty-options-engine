"""Costs and the Black-Scholes MODEL used to turn index paths into option rupees.

There is no public multi-year archive of NIFTY option prices reachable here, so option P&L
in this study is a MODEL built on real index and India VIX minutes. It is not evidence of
executable option prices. Two clocks bound the time decay a day-trader pays:

    SESSION   one full trading day of variance decays during each session (1/252 a day).
              Harsh for a buyer: nothing is left for the overnight seller.
    CALENDAR  variance decays with wall-clock time, so a session costs about 26% of a day.
              Kind to a buyer.

Everything is vectorised over numpy arrays.
"""

from dataclasses import dataclass

import numpy as np

SESSION, CALENDAR = "SESSION", "CALENDAR"
SESSION_MIN = 375
YEAR_SESSIONS = 252.0
YEAR_MINUTES = 365.0 * 24 * 60
_ERFC = (-1.26551223, 1.00002368, 0.37409196, 0.09678418, -0.18628806,
         0.27886807, -1.13520398, 1.48851587, -0.82215223, 0.17087277)


def ncdf(x):
    """Normal CDF from a Chebyshev fit of erfc (relative error below 1.2e-7), fast on arrays."""
    z = np.asarray(x, float) / np.sqrt(2.0)
    t = 1.0 / (1.0 + 0.5 * np.abs(z))
    poly = 0.0
    for c in reversed(_ERFC):
        poly = poly * t + c
    tail = 0.5 * t * np.exp(-z * z + poly)
    return np.where(z >= 0, 1.0 - tail, tail)


def years_left(clock, slot, sessions_after, calendar_days):
    """Time to 15:30 on expiry day, in years, just after bar `slot` has closed.

    sessions_after: trading sessions after today up to and including expiry day.
    calendar_days : calendar days from today to expiry day.
    """
    left_today = SESSION_MIN - 1 - np.asarray(slot, float)
    if clock == SESSION:
        return (np.asarray(sessions_after, float) + left_today / SESSION_MIN) / YEAR_SESSIONS
    if clock == CALENDAR:
        return (np.asarray(calendar_days, float) * 1440.0 + left_today) / YEAR_MINUTES
    raise ValueError(clock)


def option_price(spot, strike, iv, years, call, rate=0.065, carry=0.012):
    """Black-Scholes with a dividend yield; intrinsic value when no time or variance is left."""
    spot, strike, iv, years = (np.asarray(x, float) for x in (spot, strike, iv, years))
    sign = np.where(call, 1.0, -1.0)
    fwd = spot * np.exp((rate - carry) * years)
    vol = iv * np.sqrt(np.maximum(years, 0.0))
    safe = np.where(vol > 1e-9, vol, 1.0)
    d1 = np.log(fwd / strike) / safe + 0.5 * safe
    value = sign * (fwd * ncdf(sign * d1) - strike * ncdf(sign * (d1 - safe)))
    value = np.where(vol > 1e-9, value, np.maximum(sign * (fwd - strike), 0.0))
    return np.exp(-rate * years) * value


def implied_vol(price, spot, strike, years, call, **kw):
    """Bisection. NaN where the price is outside the 0.5%..300% volatility range."""
    price = np.asarray(price, float)
    lo, hi = np.full(price.shape, 0.005), np.full(price.shape, 3.0)
    bad = ((option_price(spot, strike, lo, years, call, **kw) > price)
           | (option_price(spot, strike, hi, years, call, **kw) < price) | ~np.isfinite(price))
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        low = option_price(spot, strike, mid, years, call, **kw) < price
        lo, hi = np.where(low, mid, lo), np.where(low, hi, mid)
    return np.where(bad, np.nan, 0.5 * (lo + hi))


@dataclass(frozen=True)
class Costs:
    """December 2026 rates; the same numbers as app/config/settings.py (tested)."""
    brokerage: float = 20.0
    stt_sell: float = 0.0015
    exchange: float = 0.0003503
    sebi: float = 0.000001
    stamp_buy: float = 0.00003
    gst: float = 0.18

    def order(self, premium, units, sell):
        turnover = np.asarray(premium, float) * units
        fees = turnover * (self.exchange + self.sebi)
        tax = turnover * (self.stt_sell if sell else self.stamp_buy)
        return self.brokerage + fees + (self.brokerage + fees) * self.gst + tax


def half_spread(price, multiple=1.0, floor=0.25, fraction=0.0025):
    """ASSUMPTION: one side costs max(Rs 0.25, 0.25% of premium), spread plus slippage.
    The repository's earlier studies used max(0.05, 0.25%)."""
    return multiple * np.maximum(floor, fraction * np.asarray(price, float))


def net_rupees(entry_mid, exit_mid, units, multiple=1.0, costs=Costs()):
    """Buy at mid + half-spread, sell at mid - half-spread, pay all charges."""
    buy = entry_mid + half_spread(entry_mid, multiple)
    sell = np.maximum(exit_mid - half_spread(exit_mid, multiple), 0.0)
    return (sell - buy) * units - costs.order(buy, units, False) - costs.order(sell, units, True)
