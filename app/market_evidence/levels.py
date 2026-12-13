"""Reference levels, level interaction (acceptance / rejection / sweep) and FVG / IFVG.

Deterministic definitions (thresholds in config.EvidenceThresholds), recomputed from
completed bars every cycle, so a restart gives identical answers.

buffer b = max(level_buffer_points, level_buffer_atr * ATR)

From below a level L (mirror for above):
  BREAK_PENDING        a completed bar traded above L, and the episode is not resolved
  ACCEPTED_ABOVE       a close > L + b, then `accept_confirm_bars` completed bars that do
                       NOT close back below L; the reference side flips to above
  REJECTED_FROM_BELOW  price traded above L, then a close back at/below L within
                       `reject_within_bars` bars (same bar = 0). With an excursion
                       >= sweep_min_atr * ATR it is also recorded as a SWEEP of L.
                       A later return is still REJECTED, flagged within_reject_window=False
                       and never a sweep.
                       A sweep does NOT imply reversal; it is only recorded.
  APPROACH             no open episode and |close - L| <= approach_atr * ATR
  NO_INTERACTION       none of the above
  UNKNOWN              ATR unavailable
An event stays the reported state for `event_memory_bars` bars.

FVG (3-candle): bullish when low[i] > high[i-2], zone [high[i-2], low[i]]; bearish when
high[i] < low[i-2], zone [high[i], low[i-2]]; size >= max(fvg_min_points, fvg_min_atr*ATR).
A bullish FVG is violated by a close below its lower bound (minus buffer); it then
becomes a bearish IFVG, "retested" when a later bar trades back up to that bound.
Bearish mirrors. Descriptive context only: no trade is ever generated from these.
"""

from app.market_evidence.models import missing, ok


def confirmed_swings(bars, strength):
    """[(index, price, is_high)] for fractal swings confirmed by `strength` bars each side."""
    out = []
    for i in range(strength, len(bars) - strength):
        window = bars[i - strength:i + strength + 1]
        if all(bars[i].high > b.high for j, b in enumerate(window) if j != strength):
            out.append((i, bars[i].high, True))
        if all(bars[i].low < b.low for j, b in enumerate(window) if j != strength):
            out.append((i, bars[i].low, False))
    return out


def reference_levels(struct, bars, today_index, cfg):
    """[(level_type, price, known_from_index)] over the combined bar list."""
    f = struct["features"]
    levels = []
    for name, kind in (("pdh", "PDH"), ("pdl", "PDL")):
        if f[name].ok:
            levels.append((kind, f[name].value, today_index))
    if struct["or"] is not None:
        orh, orl = struct["or"]
        known = today_index + max(1, cfg.opening_range_minutes // 5)
        levels += [("OR_HIGH", orh, known), ("OR_LOW", orl, known)]
    swings = confirmed_swings(bars, cfg.swing_strength)
    for is_high, kind in ((True, "SWING_HIGH"), (False, "SWING_LOW")):
        latest = [s for s in swings if s[2] is is_high and s[0] + cfg.swing_strength < len(bars)]
        if latest:
            i, level, _ = latest[-1]
            levels.append((kind, level, max(i + cfg.swing_strength + 1, today_index)))
    return levels


def interaction(bars, level, known_from, atr, cfg):
    """Classify how price has interacted with one level, from bar `known_from` on."""
    if atr is None or atr <= 0:
        return {"state": "UNKNOWN", "reason": "ATR unavailable"}
    if known_from >= len(bars):
        return {"state": "NO_INTERACTION", "reason": "level not active yet"}
    buffer = max(cfg.level_buffer_points, cfg.level_buffer_atr * atr)
    first = bars[known_from]
    side = "below" if first.open < level else "above" if first.open > level else (
        "below" if first.close <= level else "above")
    episode = None             # open break: start index, max excursion, acceptance candidate index
    event = None
    for j in range(known_from, len(bars)):
        bar = bars[j]
        up = side == "below"
        beyond = (bar.high > level) if up else (bar.low < level)
        excursion = (bar.high - level) if up else (level - bar.low)
        closed_back = (bar.close <= level) if up else (bar.close >= level)
        clear = (bar.close > level + buffer) if up else (bar.close < level - buffer)
        if episode is None:
            if not beyond:
                continue
            episode = {"start": j, "max": excursion, "outside": 0, "candidate": None, "confirm": 0}
        else:
            episode["max"] = max(episode["max"], excursion if beyond else 0.0)
        if closed_back:
            elapsed = j - episode["start"]
            kind = "REJECTED_FROM_BELOW" if up else "REJECTED_FROM_ABOVE"
            event = {"state": kind, "at": j, "break_distance_points": episode["max"],
                     "bars_outside_level": episode["outside"], "close_back_inside": True,
                     "time_to_reclaim_bars": elapsed,
                     "sweep": elapsed <= cfg.reject_within_bars and episode["max"] >= cfg.sweep_min_atr * atr,
                     "within_reject_window": elapsed <= cfg.reject_within_bars}
            episode = None
            continue
        episode["outside"] += 1
        if episode["candidate"] is None:
            if clear:
                episode["candidate"] = j
            continue
        episode["confirm"] += 1
        if episode["confirm"] >= cfg.accept_confirm_bars:
            event = {"state": "ACCEPTED_ABOVE" if up else "ACCEPTED_BELOW", "at": j,
                     "break_distance_points": episode["max"], "bars_outside_level": episode["outside"],
                     "close_back_inside": False, "time_to_reclaim_bars": None, "sweep": False,
                     "within_reject_window": None}
            side = "above" if up else "below"
            episode = None
    last = len(bars) - 1
    close = bars[last].close
    if episode is not None:
        state = {"state": "BREAK_PENDING", "break_distance_points": episode["max"],
                 "bars_outside_level": episode["outside"], "close_back_inside": False}
    elif event is not None and last - event["at"] < cfg.event_memory_bars:
        state = dict(event, age_bars=last - event["at"])
    elif abs(close - level) <= cfg.approach_atr * atr:
        state = {"state": "APPROACH"}
    else:
        state = {"state": "NO_INTERACTION"}
    if "break_distance_points" in state:
        state["break_distance_atr"] = state["break_distance_points"] / atr
        state["max_excursion"] = state["break_distance_points"]
    return state


def fvgs(today, atr, cfg):
    """All FVGs formed today with their lifecycle up to the last completed bar."""
    if atr is None or atr <= 0:
        return None
    minimum = max(cfg.fvg_min_points, cfg.fvg_min_atr * atr)
    out = []
    for i in range(2, len(today)):
        a, c = today[i - 2], today[i]
        if c.low > a.high and c.low - a.high >= minimum:
            out.append({"direction": "BULLISH", "lower": a.high, "upper": c.low, "formed": i})
        elif c.high < a.low and a.low - c.high >= minimum:
            out.append({"direction": "BEARISH", "lower": c.high, "upper": a.low, "formed": i})
    buf = cfg.fvg_violation_buffer_points
    for gap in out:
        size = gap["upper"] - gap["lower"]
        gap.update(size_points=size, size_atr=size / atr, retest=False, active=True,
                   filled_percent=0.0, break_index=None, retest_index=None)
        bullish = gap["direction"] == "BULLISH"
        for j in range(gap["formed"] + 1, len(today)):
            bar = today[j]
            if gap["break_index"] is None:
                into = (bar.low <= gap["upper"]) if bullish else (bar.high >= gap["lower"])
                gap["retest"] = gap["retest"] or into
                depth = (gap["upper"] - bar.low) if bullish else (bar.high - gap["lower"])
                gap["filled_percent"] = max(gap["filled_percent"], min(1.0, max(0.0, depth / size)))
                violated = (bar.close < gap["lower"] - buf) if bullish else (bar.close > gap["upper"] + buf)
                if violated:
                    gap["break_index"], gap["active"] = j, False
                elif gap["filled_percent"] >= 1.0:
                    gap["active"] = False
            elif gap["retest_index"] is None:
                back = (bar.high >= gap["lower"]) if bullish else (bar.low <= gap["upper"])
                if back:
                    gap["retest_index"] = j
        gap["age_bars"] = len(today) - 1 - gap["formed"]
    return out


def compute(struct, bars, today_date, cfg) -> dict:
    atr = struct["atr"]
    today = struct["today"]
    out = {}
    if not today:
        out["level_interaction"] = missing("no completed bar today")
        return {"features": out, "levels": [], "fvg": missing("no bars"), "ifvg": missing("no bars"),
                "sweep": missing("no bars")}
    today_index = len(bars) - len(today)
    close = today[-1].close
    levels = reference_levels(struct, bars, today_index, cfg)
    results = []
    for kind, level, known in levels:
        state = interaction(bars, level, known, atr, cfg)
        results.append({"level_type": kind, "level_price": level, "distance": close - level, **state})
    if results:
        nearest = min(results, key=lambda r: abs(r["distance"]))
        out["nearest_reference_level"] = ok(nearest["level_type"])
        out["nearest_level_price"] = ok(nearest["level_price"])
        out["nearest_level_distance"] = ok(nearest["distance"])
        out["level_interaction"] = (ok(f"{nearest['state']}_{nearest['level_type']}")
                                    if nearest["state"] != "UNKNOWN" else missing("ATR unavailable"))
    else:
        for name in ("nearest_reference_level", "nearest_level_price", "nearest_level_distance",
                     "level_interaction"):
            out[name] = missing("no reference levels yet")
    # Most recent sweep / acceptance across levels (still within event memory)
    events = [r for r in results if r["state"].startswith(("REJECTED", "ACCEPTED"))]
    sweeps = [r for r in events if r.get("sweep")]
    if atr is None:
        sweep = missing("ATR unavailable")
    elif sweeps:
        s = min(sweeps, key=lambda r: r.get("age_bars", 0))
        sweep = ok({"state": "SWEPT_HIGH" if s["state"] == "REJECTED_FROM_BELOW" else "SWEPT_LOW",
                    "level_type": s["level_type"], "level_price": s["level_price"],
                    "break_distance_points": s["break_distance_points"],
                    "break_distance_atr": s["break_distance_atr"],
                    "bars_outside_level": s["bars_outside_level"], "close_back_inside": True,
                    "max_excursion": s["max_excursion"], "time_to_reclaim_bars": s["time_to_reclaim_bars"],
                    "age_bars": s.get("age_bars")})
    else:
        sweep = ok({"state": "NONE"})
    gaps = fvgs(today, atr, cfg)
    if gaps is None:
        fvg = ifvg = missing("ATR unavailable")
    else:
        active = [g for g in gaps if g["active"]]
        nearest = min(active, key=lambda g: min(abs(close - g["lower"]), abs(close - g["upper"])), default=None)
        fvg = ok({"active_count": len(active), "formed_today": len(gaps),
                  "nearest": None if nearest is None else {
                      k: nearest[k] for k in ("direction", "lower", "upper", "size_points", "size_atr",
                                              "age_bars", "filled_percent", "active", "retest")}})
        broken = [g for g in gaps if g["break_index"] is not None]
        if broken:
            g = max(broken, key=lambda x: x["break_index"])
            bound = g["lower"] if g["direction"] == "BULLISH" else g["upper"]
            ifvg = ok({"state": "RETESTED" if g["retest_index"] is not None else "BROKEN",
                       "original_fvg_direction": g["direction"],
                       "ifvg_direction": "BEARISH" if g["direction"] == "BULLISH" else "BULLISH",
                       "lower": g["lower"], "upper": g["upper"],
                       "break_timestamp": today[g["break_index"]].start,
                       "retest_timestamp": today[g["retest_index"]].start if g["retest_index"] is not None else None,
                       "distance_from_ifvg": close - bound})
        else:
            ifvg = ok({"state": "NONE"})
    return {"features": out, "levels": results, "fvg": fvg, "ifvg": ifvg, "sweep": sweep}
