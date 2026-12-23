"""Turn entries into model rupees. Decide on a closed minute, fill at a later minute's open."""

from dataclasses import dataclass
from datetime import date

import numpy as np

from research.edge_dec23 import model
from research.edge_dec23.data import MINUTES, expiry_flags
from research.edge_dec23.signals import Entries, as_of

REFERENCE = 25_000.0
LOT = 65
LOSS_STOP = 3_000.0


@dataclass(frozen=True)
class Setting:
    clock: str = model.SESSION
    iv_ratio: float = 0.85
    spread: float = 1.0
    delay: int = 0                    # extra minutes before every fill
    stop: float | None = LOSS_STOP
    iv_exit_points: float = 0.0       # added to exit volatility, in points (-1 = one point lower)


def next_expiry(dates):
    """(sessions after today, calendar days) to the first weekly expiry strictly after today.

    Counterfactual before Feb 2019, when NIFTY had monthly options only. Rows after the last
    expiry in the data get sessions_after = 0, meaning "unknown", and are not priced.
    """
    flags = np.flatnonzero(expiry_flags(dates, "19000101"))
    days = np.array([date(int(d[:4]), int(d[4:6]), int(d[6:])).toordinal() for d in dates])
    rows = np.arange(len(dates))
    at = np.searchsorted(flags, rows, side="right")
    known = at < len(flags)
    target = np.where(known, flags[np.minimum(at, len(flags) - 1)], rows)
    return target - rows, days[target] - days


def first_open(opens, slot_, limit=5):
    """First finite open at or after slot_, waiting at most `limit` minutes; else NaN."""
    n, width = opens.shape
    out = np.full(n, np.nan)
    for step in range(limit + 1):
        i = slot_ + step
        inside = i < width
        value = np.where(inside, opens[np.arange(n), np.minimum(i, width - 1)], np.nan)
        out = np.where(np.isnan(out), value, out)
    return out


def simulate(m, e: Entries, s: Setting = Setting()):
    """Per-trade dict of arrays: net, gross_mid (no costs), points, stopped, premium, priced."""
    n, days = len(e.row), e.hold + 1
    width = MINUTES * days
    rows = e.row[:, None] + np.arange(days)
    close = as_of(m.close, 5)[rows].reshape(n, width)
    opens = m.open[rows].reshape(n, width)
    vix = m.vix[rows].reshape(n, width)
    after, calendar = next_expiry(m.dates)
    if e.hold:                                    # nearest expiry after the exit session
        last = e.row + e.hold
        known = after[last] > 0
        ordinal = np.array([date(int(d[:4]), int(d[4:6]), int(d[6:])).toordinal() for d in m.dates])
        sessions = after[last] + e.hold
        cal = calendar[last] + ordinal[last] - ordinal[e.row]
        offset_cal = ordinal[rows] - ordinal[e.row][:, None]
    else:
        known, sessions, cal = after[e.row] > 0, after[e.row], calendar[e.row]
        offset_cal = np.zeros((n, 1), int)
    minute = np.tile(np.arange(MINUTES), days)
    held = np.repeat(np.arange(days), MINUTES)
    years = model.years_left(s.clock, minute[None, :], sessions[:, None] - held[None, :],
                             cal[:, None] - np.repeat(offset_cal, MINUTES, axis=1))

    at = np.arange(n)
    spot0 = close[at, e.decision]
    scale = (REFERENCE / spot0)[:, None]
    close, opens = close * scale, opens * scale
    iv = vix / 100.0 * s.iv_ratio
    legs = [(True, e.direction >= 0), (False, e.direction <= 0)]

    def value(spot, vol, t):
        total = np.zeros(np.shape(spot))
        for call, used in legs:
            u = used if np.ndim(spot) == 1 else used[:, None]
            total = total + np.where(u, model.option_price(spot, REFERENCE, vol, t, call), 0.0)
        return total

    enter = e.decision + 1 + s.delay
    known_at_entry = enter - 1
    s_in = first_open(opens, enter)
    mid_in = value(s_in, iv[at, known_at_entry], years[at, known_at_entry])
    scheduled = e.exit + e.hold * MINUTES
    last_slot = np.minimum(scheduled, width - 1)
    stopped = np.zeros(n, bool)
    if s.stop is not None:
        path = value(close, iv, years)
        slots = np.arange(width)[None, :]
        live = (slots >= enter[:, None]) & (slots < scheduled[:, None])
        with np.errstate(invalid="ignore"):
            hit = live & ((path - mid_in[:, None]) * LOT <= -s.stop)
        stopped = hit.any(1)
        last_slot = np.where(stopped, hit.argmax(1), last_slot)
    s_out = first_open(opens, last_slot + 1 + s.delay)
    j = np.minimum(last_slot + s.delay, width - 1)
    vol_out = np.maximum(iv[at, j] + s.iv_exit_points / 100.0, 0.01)
    mid_out = value(s_out, vol_out, years[at, j])

    # two legs pay two sets of orders; split the premium per leg for charges and spread
    net = np.zeros(n)
    for call, used in legs:
        a = model.option_price(s_in, REFERENCE, iv[at, known_at_entry], years[at, known_at_entry], call)
        b = model.option_price(s_out, REFERENCE, vol_out, years[at, j], call)
        net = net + np.where(used, model.net_rupees(a, b, LOT, s.spread), 0.0)
    priced = known & np.isfinite(net)
    side = np.where(e.direction == 0, 1, e.direction)
    return dict(net=np.where(priced, net, np.nan), gross_mid=(mid_out - mid_in) * LOT,
                points=(s_out - s_in) * side, stopped=stopped, premium=mid_in * LOT, priced=priced)
