"""Run a strategy spec on history: as-of features -> index simulation (research.screen)
-> REAL expired option prints with modelled spread and statutory charges
(research.option_sim). A trade whose option has no print within 10 minutes is
unpriced and skipped, never estimated.

Windows: in-sample 2024-10-01..2026-01-31 (option history start .. IS end); the
out-of-sample window after it is run at most once per spec, only after an IS pass.
"""

import math
import statistics
from bisect import bisect_right
from datetime import date
from functools import lru_cache

from research import option_sim, screen
from research.download_history import load_index
from research.factory.spec import WEEKDAYS

IS_WINDOW = ("2024-10-01", "2026-01-31")
OOS_WINDOW = ("2026-02-01", option_sim.OOS_END)
MIN_IS_TRADES = 60
MIN_OOS_TRADES = 20
ALPHA = 0.05


def alpha_at(attempt):
    """In-sample bar for the k-th counted attempt (30 Oct, review R4). 0.05/k is not summable
    (0.259 by attempt 100), so spend alpha_k = 0.05 * 6 / (pi^2 k^2): every term is positive
    and the sum over all k is exactly 0.05, however long the search runs. k is the global
    attempt number (attempts 1-3 under the old 0.05/k bar are not refunded). This bounds the
    in-sample error budget only; ideas are still proposed adaptively from earlier results."""
    return ALPHA * 6 / (math.pi ** 2 * max(1, attempt) ** 2)


def _ema(previous, value, length):
    return value if previous is None else previous + (value - previous) * 2 / (length + 1)


@lru_cache(maxsize=1)
def market():
    """date -> (Day, [feature dict per bar]); continuous indicators across sessions."""
    days = screen.build_days()
    vix = load_index("VIX")
    vix_days = sorted(vix)
    vix_close = {d: vix[d][-1][4] for d in vix_days if vix[d]}
    out = {}
    ema9 = ema21 = gain = loss = last = None
    daily_closes = []
    previous = None
    for day in days:
        bars = day.bars
        prior_vix = next((vix_close[d] for d in reversed(vix_days[:bisect_right(vix_days, day.date)])
                          if d < day.date and d in vix_close), None)
        vix_bars = sorted(vix.get(day.date, []))
        vix_stamps = [b[0] for b in vix_bars]
        rv_iv = None
        if prior_vix and len(daily_closes) >= 6:
            rets = [math.log(b / a) for a, b in zip(daily_closes[-6:], daily_closes[-5:])]
            rv_iv = statistics.pstdev(rets) * math.sqrt(252) * 100 / prior_vix
        expiry = option_sim.expiry_for(day.date)
        dte = (date.fromisoformat(expiry) - date.fromisoformat(day.date)).days if expiry else None
        open0 = bars[0][1]
        feats, high, low = [], -math.inf, math.inf
        for i, (ts, o, h, l, c) in enumerate(bars):
            if last is not None:
                change = c - last
                gain = _ema(gain, max(change, 0.0), 27)          # Wilder 14 == EMA 27
                loss = _ema(loss, max(-change, 0.0), 27)
            ema9, ema21, last = _ema(ema9, c, 9), _ema(ema21, c, 21), c
            high, low = max(high, h), min(low, l)
            atr = day.atr[i]
            j = bisect_right(vix_stamps, ts) - 1
            vix_now = vix_bars[j][4] if j >= 0 else None
            f = {"gap_pct": (open0 - day.prev_close) / day.prev_close * 100,
                 "ret_open_pct": (c - open0) / open0 * 100,
                 "atr_pct": atr / c * 100, "dte": dte, "rv_iv": rv_iv,
                 "vix": vix_now,
                 "vix_chg_pct": (vix_now - prior_vix) / prior_vix * 100 if vix_now and prior_vix else None,
                 "rsi14": None if gain is None else (100.0 if loss == 0 else 100 - 100 / (1 + gain / loss))}
            if atr > 0:
                f.update({"ret_3bar_atr": (c - bars[i - 3][4]) / atr if i >= 3 else None,
                          "dist_vwap_atr": (c - day.vwap[i]) / atr,
                          "dist_prev_close_atr": (c - day.prev_close) / atr,
                          "ema_9_21_atr": (ema9 - ema21) / atr,
                          "bar_range_atr": (h - l) / atr,
                          "day_range_atr": (high - low) / atr})
                if i >= 2:
                    f["dist_or_high_atr"] = (c - max(b[2] for b in bars[:3])) / atr
                    f["dist_or_low_atr"] = (c - min(b[3] for b in bars[:3])) / atr
                if previous is not None:
                    f["dist_prev_high_atr"] = (c - max(b[2] for b in previous.bars)) / atr
                    f["dist_prev_low_atr"] = (c - min(b[3] for b in previous.bars)) / atr
            feats.append(f)
        out[day.date] = (day, feats)
        daily_closes.append(bars[-1][4])
        previous = day
    return out


def feature_percentiles(window=IS_WINDOW, points=(10, 50, 90)):
    """In-sample distribution of each feature over entry-time bars (09:20-14:30), so
    the inventor picks thresholds that actually occur."""
    values = {}
    for key, (day, feats) in market().items():
        if window[0] <= key <= window[1]:
            for i in screen.window(day, "09:20", "14:30"):
                for name, value in feats[i].items():
                    if value is not None:
                        values.setdefault(name, []).append(value)
    out = {}
    for name, series in values.items():
        series.sort()
        out[name] = {f"p{p}": round(series[min(len(series) - 1, len(series) * p // 100)], 3) for p in points}
    return out


def _holds(value, op, threshold):
    if value is None:
        return False
    return {">": value > threshold, ">=": value >= threshold,
            "<": value < threshold, "<=": value <= threshold}[op]


@lru_cache(maxsize=1)
def _settings():
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    return load_settings()


def signals(spec, window):
    """Index trades (research.screen format), at most one per day, in date order."""
    start, end = spec["entry_window"]
    sign = 1 if spec["direction"] == "LONG" else -1
    out = []
    for key, (day, feats) in sorted(market().items()):
        if not window[0] <= key <= window[1]:
            continue
        weekday = date.fromisoformat(key).weekday()               # special Saturday sessions: skipped
        if weekday >= 5 or WEEKDAYS[weekday] not in spec["weekdays"] or feats[0]["dte"] is None:
            continue
        for i in screen.window(day, start, end):
            if all(_holds(feats[i].get(c["feature"]), c["op"], c["value"]) for c in spec["conditions"]):
                close, atr = day.bars[i][4], day.atr[i]
                if atr <= 0:
                    break
                stop = close - sign * spec["stop_atr"] * atr
                target = None if spec["target_atr"] is None else close + sign * spec["target_atr"] * atr
                trade = screen.simulate(day, i, sign, close, stop, target, spec["exit_clock"])
                if trade:
                    out.append(trade)
                break                                         # one signal per day
    return out


def evaluate(spec, window):
    trades = signals(spec, window)
    priced, unpriced = [], 0
    for trade in trades:
        result, _ = option_sim.price_trade(trade, spec["vehicle"], _settings())
        if result is None:
            unpriced += 1
        else:
            priced.append({**result, "time": trade["time"], "exit_time": trade["exit_time"], "how": trade["how"]})
    return {"window": list(window), "signals": len(trades), "unpriced": unpriced, **stats(priced)}


def stats(priced):
    r = [p["R"] for p in priced]
    net = [p["net"] for p in priced]
    n = len(r)
    if n < 2:
        return {"n": n, "mean_R": None, "mean_net": None, "total_net": round(sum(net), 2), "win_rate": None,
                "t": None, "p": None, "halves_positive": False}
    sd = statistics.stdev(r)
    t = statistics.fmean(r) / (sd / math.sqrt(n)) if sd > 0 else 0.0
    p = 0.5 * math.erfc(t / math.sqrt(2))                      # one-sided, normal approximation
    half = n // 2
    halves = [statistics.fmean(r[:half]) if half else 0, statistics.fmean(r[half:])]
    return {"n": n, "mean_R": round(statistics.fmean(r), 4), "mean_net": round(statistics.fmean(net), 2),
            "total_net": round(sum(net), 2), "win_rate": round(sum(x > 0 for x in net) / n, 3),
            "t": round(t, 3), "p": p, "halves_positive": all(h > 0 for h in halves)}


def is_pass(result, attempts):
    """In-sample gate. `attempts` = every counted factory attempt so far, this one included;
    the bar is alpha_at(attempts), so the total in-sample error budget stays at most 0.05."""
    return (result["n"] >= MIN_IS_TRADES and result["mean_net"] is not None and result["mean_net"] > 0
            and result["mean_R"] > 0 and result["halves_positive"] and result["p"] < alpha_at(attempts))


def oos_pass(result):
    return (result["n"] >= MIN_OOS_TRADES and result["mean_net"] is not None and result["mean_net"] > 0
            and result["mean_R"] > 0 and result["p"] < ALPHA)
