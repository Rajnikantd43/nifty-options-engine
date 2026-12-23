"""The six registered entry rules (docs/EDGE_RESEARCH_DEC23.md), as pure functions.

Each returns Entries: session row, decision slot, scheduled exit slot, direction (+1 call,
-1 put, 0 both legs) and number of sessions held. A rule may read only bars closed at or
before its decision slot; tests/test_edge_dec23.py corrupts everything later and checks that
the entries do not move.
"""

from dataclasses import dataclass

import numpy as np

from research.edge_dec23.data import expiry_flags, slot, usable

HALF_HOURS = ("10:00", "10:30", "11:00", "11:30", "12:00", "12:30", "13:00", "13:30", "14:00",
              "14:30", "15:00")


@dataclass
class Entries:
    row: np.ndarray
    decision: np.ndarray
    exit: np.ndarray
    direction: np.ndarray
    hold: int = 0                    # extra sessions held after the entry session


class Market:
    """Arrays every rule needs. Rows are calendar sessions (at least 100 NIFTY minutes)."""

    def __init__(self, data):
        keep = np.isfinite(data["NIFTY"][:, :, 3]).sum(1) >= 100
        self.dates = np.asarray(data["dates"])[keep]
        self.open, self.close = data["NIFTY"][keep][:, :, 0], data["NIFTY"][keep][:, :, 3]
        self.bank_open, self.bank = data["BANKNIFTY"][keep][:, :, 0], data["BANKNIFTY"][keep][:, :, 3]
        self.vix = as_of(data["INDIAVIX"][keep][:, :, 3], 10)
        self.ok = usable({k: data[k][keep] for k in ("NIFTY", "INDIAVIX")})
        self.day_open = as_of(self.open[:, ::-1], 374)[:, -1]          # first valid open
        self.prev_close = np.r_[np.nan, as_of(self.close, 374)[:-1, -1]]
        self.prev_vix = np.r_[np.nan, self.vix[:-1, -1]]
        self.sd = self.prev_vix / 100.0 / np.sqrt(252.0)
        self.expiry = expiry_flags(self.dates, "20160527")             # NIFTY monthly, weekly later

    def __len__(self):
        return len(self.dates)


def as_of(x, max_age):
    """Last known value at each slot, at most `max_age` slots old (never a later one)."""
    x = np.asarray(x, float)
    idx = np.where(np.isfinite(x), np.arange(x.shape[1]), -10_000)
    last = np.maximum.accumulate(idx, axis=1)
    out = np.take_along_axis(x, np.maximum(last, 0), axis=1)
    return np.where(np.arange(x.shape[1]) - last <= max_age, out, np.nan)


def _fixed(rows, decision, exit_, direction, hold=0):
    n = len(rows)
    return Entries(rows, np.full(n, slot(decision)), np.full(n, slot(exit_)),
                   np.asarray(direction, int), hold)


def h1_noise_area(m, lookback=14):
    clocks = [slot(c) for c in HALF_HOURS]
    price = as_of(m.close, 5)[:, clocks]
    move = np.abs(price / m.day_open[:, None] - 1.0)
    rows, dec, ext, sign = [], [], [], []
    top, bottom = np.fmax(m.day_open, m.prev_close), np.fmin(m.day_open, m.prev_close)
    for k in np.flatnonzero(m.ok):
        if k < lookback or not np.isfinite(m.prev_close[k]):
            continue
        past = move[k - lookback:k]
        if np.isnan(past).any():
            continue
        s = past.mean(0)
        up, down = top[k] * (1 + s), bottom[k] * (1 - s)
        side = np.where(price[k] > up, 1, np.where(price[k] < down, -1, 0))
        hits = np.flatnonzero(side[:-1])                                # 15:00 only exits
        if not len(hits):
            continue
        j = hits[0]
        back = np.flatnonzero(side[j + 1:] != side[j])
        rows.append(k)
        dec.append(clocks[j])
        sign.append(side[j])
        ext.append(clocks[j + 1 + back[0]] if len(back) else slot("15:15"))
    return Entries(*(np.array(a, int) for a in (rows, dec, ext, sign)))


def h2_expiry_reversal(m, threshold=0.5):
    move = as_of(m.close, 5)[:, slot("11:50")] / m.day_open - 1.0
    k = np.flatnonzero(m.ok & m.expiry & (np.abs(move) >= threshold * m.sd))
    return _fixed(k, "11:50", "15:15", -np.sign(move[k]))


def h3_late_chase(m, threshold=1.0):
    move = as_of(m.close, 5)[:, slot("14:45")] / m.prev_close - 1.0
    k = np.flatnonzero(m.ok & (np.abs(move) >= threshold * m.sd))
    return _fixed(k, "14:45", "15:20", np.sign(move[k]))


def realised_ratio(m, sessions=5):
    """Annualised realised volatility of the last `sessions` sessions / closing VIX, per row."""
    five = as_of(m.close, 5)[:, 4::5]
    path = np.log(np.c_[m.prev_close, m.day_open, five])
    daily = (np.diff(path, axis=1) ** 2).sum(1)
    total = np.full(len(m), np.nan)
    for k in range(sessions - 1, len(m)):
        total[k] = daily[k - sessions + 1:k + 1].sum()
    return np.sqrt(total * 252.0 / sessions) * 100.0 / m.vix[:, -1]


def h4_cheap_convexity(m, window=250, percentile=80.0):
    ratio, rows = realised_ratio(m), []
    for k in np.flatnonzero(m.ok):
        past = ratio[max(0, k - 1 - window):max(0, k - 1)]
        past = past[np.isfinite(past)]
        if k and len(past) >= 200 and ratio[k - 1] >= np.percentile(past, percentile):
            rows.append(k)
    return _fixed(np.array(rows, int), "09:20", "15:15", np.zeros(len(rows)))


def h5_bank_lead(m, lookback=60):
    s = slot("10:15")
    n = as_of(m.close, 5)[:, s] / m.day_open - 1.0
    b = as_of(m.bank, 5)[:, s] / as_of(m.bank_open[:, ::-1], 374)[:, -1] - 1.0
    rows, sign = [], []
    for k in np.flatnonzero(m.ok):
        x, y = n[max(0, k - lookback):k], b[max(0, k - lookback):k]
        good = np.isfinite(x) & np.isfinite(y)
        if good.sum() < 50 or not np.isfinite(n[k] + b[k]):
            continue
        beta = np.sum(x[good] * y[good]) / np.sum(x[good] ** 2)
        residual = y[good] - beta * x[good]
        z = (b[k] - beta * n[k]) / residual.std(ddof=1)
        if abs(z) >= 1.0:
            rows.append(k)
            sign.append(np.sign(z))
    return _fixed(np.array(rows, int), "10:15", "15:15", np.array(sign))


def h6_turn_of_month(m):
    month = np.array([d[:6] for d in m.dates])
    last = np.flatnonzero(month[1:] != month[:-1])                      # last session of a month
    k = last[(last >= 1) & (last + 3 < len(m))] - 1
    k = k[[m.ok[a:a + 5].all() for a in k]]
    return _fixed(k, "15:15", "15:15", np.ones(len(k)), hold=4)


RULES = {"H1": h1_noise_area, "H2": h2_expiry_reversal, "H3": h3_late_chase,
         "H4": h4_cheap_convexity, "H5": h5_bank_lead, "H6": h6_turn_of_month}
