"""Pre-trade time machine: how often would this plan hit its target first, its stop first,
or neither by 15:10, if the rest of today behaves like recent NIFTY sessions?

Idea from the public MIT day-trader-skill "trader-timemachine" (US stocks, Yahoo data),
re-implemented for NIFTY on our own data; no code copied. Research only: it never reaches
the engine, the risk engine, the notifier or a broker.

Fixed before any result (2 Nov 2026):
- Session = the 71 five-minute bars starting 09:15..15:05 (no real bars after 15:10 since
  3 Aug 2026). Only FULL sessions (all 71 bars) enter a pool; a pool holds only days before
  the decision day.
- A plan is (decision bar, direction, entry, stop, target) in index points. Entry = the close
  of the decision bar; the path starts with the next bar, overnight-free, including its gap.
  Within a bar the stop is checked before the target (a bar touching both = stop). A bar that
  opens beyond the stop or target exits at that open. Still open after the 15:05 bar = NEITHER,
  marked at that bar's close. Net points subtract COST_POINTS (9) from every trade.
- Four estimates per plan:
    iid60       each future bar drawn from the same time of day (+-2 bars) in the last 60
                full sessions, scaled to the current price (the original skill's method);
    iid60_vol   the same, with bar moves scaled by today's ATR / the pool's ATR at that bar;
    hist60      the same plan replayed on each of the last 60 real sessions from the same bar
                (stop/target kept as multiples of that day's ATR);
    hist250     the same on the last 250 sessions.
- Verdict from expected net points E: FAVOURABLE if E > +0.1 x risk, UNFAVOURABLE if
  E < -0.1 x risk, otherwise COIN_FLIP. Seeded (default 19) so every run repeats exactly.
- The time machine is useful only if (study) its probabilities beat a constant probability
  (Brier skill > 0) AND trades it rates FAVOURABLE do better than those it rates UNFAVOURABLE,
  on days after the pool. Otherwise it is not used as a gate.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

HISTORY_INDEX = Path("C:/NiftyData/history/index")
INDEX_KEY = "NSE_INDEX|Nifty 50"
SLOTS = [(datetime(2000, 1, 1, 9, 15) + timedelta(minutes=5 * i)).strftime("%H:%M") for i in range(71)]
SLOT = {clock: i for i, clock in enumerate(SLOTS)}
COST_POINTS = 9.0
ATR_BARS = 14
WINDOW = 2
VOL_CLIP = (0.5, 2.0)
VARIANTS = ("iid60", "iid60_vol", "hist60", "hist250")
TARGET, STOP, NEITHER = 1, -1, 0


# ---------------------------------------------------------------- data

def _bars_from(path, live):
    out = {}
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if live and (row.get("instrument_key") != INDEX_KEY or row.get("closed") != "true"):
                continue
            stamp = row.get("timestamp", "")
            try:
                values = tuple(float(row[k]) for k in ("open", "high", "low", "close"))
            except (KeyError, TypeError, ValueError):
                continue
            out[stamp[:16]] = values          # "YYYY-MM-DDTHH:MM", last row wins
    return out


def load_sessions(history=HISTORY_INDEX, live_data=None, since_live=None):
    """{day: array (71, 4) of open/high/low/close} for FULL sessions only.

    History files give days before `since_live`; the live folder (data/<day>/candles_5m.csv)
    gives days from `since_live` on; a live day that is not complete falls back to history.
    Partial sessions are dropped."""
    full = lambda bars: all(clock in bars for clock in SLOTS)
    archive = {}
    for path in sorted(Path(history).glob("NIFTY_5m_*.csv")):
        for stamp, values in _bars_from(path, live=False).items():
            archive.setdefault(stamp[:10], {})[stamp[11:16]] = values
    raw = {day: bars for day, bars in archive.items() if since_live is None or day < since_live}
    if live_data is not None:
        for folder in sorted(Path(live_data).glob("20??-??-??")):
            day = folder.name
            if since_live is not None and day < since_live:
                continue
            path = folder / "candles_5m.csv"
            if not path.exists():
                continue
            bars = {stamp[11:16]: values for stamp, values in _bars_from(path, live=True).items()
                    if stamp[:10] == day}
            raw[day] = bars if full(bars) else archive.get(day, bars)
    sessions = {}
    for day, bars in raw.items():
        if full(bars):
            sessions[day] = np.array([bars[clock] for clock in SLOTS], dtype=float)
    return dict(sorted(sessions.items()))


def atr_table(sessions):
    """{day: array (71,) ATR at each bar's close}, true range over the last 14 bars, carried
    across days (yesterday's bars fill the window early in the session)."""
    out, carry, prev_close = {}, [], None
    for day, bars in sessions.items():
        values = np.empty(len(bars))
        for i, (_, high, low, close) in enumerate(bars):
            true_range = high - low if prev_close is None else max(high, prev_close) - min(low, prev_close)
            carry = (carry + [true_range])[-ATR_BARS:]
            values[i] = sum(carry) / len(carry)
            prev_close = close
        out[day] = values
    return out


def ratios(bars):
    """Per bar: open/previous close, high/open, low/open, close/open."""
    out = np.ones((len(bars), 4))
    out[1:, 0] = bars[1:, 0] / bars[:-1, 3]
    out[:, 1] = bars[:, 1] / bars[:, 0]
    out[:, 2] = bars[:, 2] / bars[:, 0]
    out[:, 3] = bars[:, 3] / bars[:, 0]
    return out


# ---------------------------------------------------------------- walking a path

def walk(o, h, l, c, entry, sign, stop, target):
    """Paths as (n, T) arrays. Returns (outcome (n,), exit price (n,))."""
    n, steps = o.shape
    outcome = np.zeros(n, dtype=int)
    exit_price = np.full(n, np.nan)
    alive = np.ones(n, dtype=bool)
    stop_s, target_s = sign * stop, sign * target
    for t in range(steps):
        so, sh, sl = sign * o[:, t], np.where(sign > 0, h[:, t], -l[:, t]), np.where(sign > 0, l[:, t], -h[:, t])
        gap_stop = alive & (so <= stop_s)
        gap_target = alive & ~gap_stop & (so >= target_s)
        bar_stop = alive & ~gap_stop & ~gap_target & (sl <= stop_s)
        bar_target = alive & ~gap_stop & ~gap_target & ~bar_stop & (sh >= target_s)
        outcome[gap_stop | bar_stop] = STOP
        outcome[gap_target | bar_target] = TARGET
        exit_price[gap_stop | gap_target] = o[gap_stop | gap_target, t]
        exit_price[bar_stop] = stop
        exit_price[bar_target] = target
        alive &= ~(gap_stop | gap_target | bar_stop | bar_target)
        if not alive.any():
            break
    exit_price[alive] = c[alive, -1]
    return outcome, exit_price


@dataclass
class Plan:
    day: str
    decision_slot: int          # index of the bar whose close is the decision moment
    direction: int              # +1 long index (CALL), -1 short index (PUT)
    entry: float
    stop: float
    target: float
    atr: float

    @property
    def risk(self):
        return abs(self.entry - self.stop)


def summarise(outcome, exit_price, plan):
    net = plan.direction * (exit_price - plan.entry) - COST_POINTS
    expected = float(net.mean())
    if expected > 0.1 * plan.risk:
        verdict = "FAVOURABLE"
    elif expected < -0.1 * plan.risk:
        verdict = "UNFAVOURABLE"
    else:
        verdict = "COIN_FLIP"
    return {"n": int(len(outcome)), "p_target": float((outcome == TARGET).mean()),
            "p_stop": float((outcome == STOP).mean()), "p_neither": float((outcome == NEITHER).mean()),
            "expected_net_points": round(expected, 2), "verdict": verdict}


# ---------------------------------------------------------------- the machine

class TimeMachine:
    def __init__(self, sessions, atrs=None):
        self.sessions = sessions
        self.days = list(sessions)
        self.atrs = atrs or atr_table(sessions)
        self.ratios = {day: ratios(bars) for day, bars in sessions.items()}

    def pool(self, day, size):
        before = [d for d in self.days if d < day]
        return before[-size:]

    def realised(self, plan):
        bars = self.sessions[plan.day][plan.decision_slot + 1:]
        outcome, exit_price = walk(*(bars[None, :, k] for k in range(4)), plan.entry, plan.direction,
                                   plan.stop, plan.target)
        return int(outcome[0]), float(plan.direction * (exit_price[0] - plan.entry) - COST_POINTS)

    def simulate(self, plan, pool_size=60, replays=4000, seed=19, vol=False):
        pool = self.pool(plan.day, pool_size)
        if len(pool) < 20 or plan.decision_slot >= len(SLOTS) - 1:
            return None
        rng = np.random.default_rng(seed)
        stack = np.stack([self.ratios[d] for d in pool])                # (P, 71, 4)
        start = plan.decision_slot + 1
        steps = len(SLOTS) - start
        scale = 1.0
        if vol:
            pool_atr = np.mean([self.atrs[d][plan.decision_slot] / self.sessions[d][plan.decision_slot, 3]
                                for d in pool])
            scale = float(np.clip((plan.atr / plan.entry) / pool_atr, *VOL_CLIP))
        o = np.empty((replays, steps)); h = np.empty_like(o); l = np.empty_like(o); c = np.empty_like(o)
        price = np.full(replays, plan.entry)
        for t in range(steps):
            slot = np.clip(start + t + rng.integers(-WINDOW, WINDOW + 1, replays), 1, len(SLOTS) - 1)
            r = stack[rng.integers(0, len(pool), replays), slot]          # (n, 4)
            r = 1 + (r - 1) * scale
            o[:, t] = price * r[:, 0]
            h[:, t] = o[:, t] * np.maximum(r[:, 1], 1.0)
            l[:, t] = o[:, t] * np.minimum(r[:, 2], 1.0)
            c[:, t] = o[:, t] * r[:, 3]
            h[:, t] = np.maximum(h[:, t], c[:, t]); l[:, t] = np.minimum(l[:, t], c[:, t])
            price = c[:, t]
        result = summarise(*walk(o, h, l, c, plan.entry, plan.direction, plan.stop, plan.target), plan)
        result["vol_scale"] = round(scale, 3)
        return result

    def history(self, plan, pool_size=60):
        """The same plan on each past session from the same bar; stop and target keep their
        distance in multiples of that day's ATR, scaled to today's price."""
        pool = self.pool(plan.day, pool_size)
        if len(pool) < 20 or plan.decision_slot >= len(SLOTS) - 1:
            return None
        k_stop = (plan.stop - plan.entry) / plan.atr
        k_target = (plan.target - plan.entry) / plan.atr
        rows = []
        for d in pool:
            bars = self.sessions[d]
            entry, atr = bars[plan.decision_slot, 3], self.atrs[d][plan.decision_slot]
            factor = plan.entry / entry
            path = bars[plan.decision_slot + 1:] * factor
            rows.append((path, entry * factor + k_stop * atr * factor, entry * factor + k_target * atr * factor))
        outcomes, exits = [], []
        for path, stop, target in rows:
            out, ex = walk(*(path[None, :, k] for k in range(4)), plan.entry, plan.direction, stop, target)
            outcomes.append(out[0])
            # that day's move in its own risk units, mapped onto today's risk
            risk_d = abs(plan.entry - stop)
            exits.append(plan.entry + (ex[0] - plan.entry) * plan.risk / risk_d if risk_d else plan.entry)
        return summarise(np.array(outcomes), np.array(exits), plan)

    def run(self, plan, replays=4000, seed=19):
        return {"iid60": self.simulate(plan, 60, replays, seed, vol=False),
                "iid60_vol": self.simulate(plan, 60, replays, seed, vol=True),
                "hist60": self.history(plan, 60),
                "hist250": self.history(plan, 250)}
