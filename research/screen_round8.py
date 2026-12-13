"""Index screen of round 8 (pre-registered 2026-10-14): S15 regime-filtered breakout.

Hypothesis: a 20-bar range breakout is taken only in a trending, multi-timeframe-aligned
regime has a positive net expectancy after costs. Filters: ADX(14) >= 25 and rising versus
3 bars earlier; the 5m close on the correct side of EMA20; the latest COMPLETED 15m and 60m
bars on the same side of their own EMA20 (longs above, shorts below).

Motivation: the 2026-10-13 paper day, where SIDEWAYS calls mostly failed while ADX rose into
a trend. Round 7 tested trend-continuation rules on IS and both failed (S13 -0.27R), so
S15 is a new filter on a related idea, not a fresh independent discovery. Expect a fail.

Protocol: the IS window 2022-01-03 .. 2026-01-31 is the gate. The holdout
2026-02-01 .. 2026-10-08 runs only after a recorded IS PASS with the same fingerprint
(research/manifest.py oos_allowed). The 9-Oct and 13-Oct setups that motivated the spec
are excluded from the holdout verdict.

Interpretations where the spec was silent (stated for review):
* ADX(14) uses Wilder smoothing over the continuous bar series. The first bar of the series
  seeds the smoothed sums, so the first ~30 bars are not meaningful.
* Higher timeframes are anchored at 09:15 and reset their buckets each session. A bucket
  completes at its last bar's close. Bias uses only buckets that completed before the bar,
  so the bar never uses its own higher-timeframe bucket (no lookahead).
* EMA20 on each timeframe is seeded with the first close and runs continuously.
* First qualifying signal per day only. Exits, costs and the 60-pt risk cap follow round 7
  (EMA9 close exit, 15:10 hard exit, 4 pts + 5 pts/hour).

    python -m research.screen_round8
"""

import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import research.screen_round7 as r7  # noqa: E402
from research.download_history import HISTORY_DIR  # noqa: E402
from research.manifest import fingerprint, oos_allowed, record_assessment, write_manifest  # noqa: E402
from research.screen import DECAY_POINTS_PER_HOUR, FRICTION_POINTS, build_days  # noqa: E402

STAGE_IS = "screen_round8"
STAGE_OOS = "screen_round8_oos"
STRATEGY = "S15"
IS_START, IS_END = "2022-01-03", "2026-01-31"
OOS_START, OOS_END = "2026-02-01", "2026-10-08"
ADX_MIN = 25.0
LOOKBACK = 20
WINDOW = ("09:30", "14:25")
SESSION_OPEN_MIN = 9 * 60 + 15
RULE = ("S15: ADX(14)>=25 and rising vs 3 bars ago; close > max high (short: < min low) of the "
        "prior 20 bars; close on the correct side of EMA20; latest completed 15m and 60m closes on "
        "the same side of their EMA20; window 09:30-14:25; first signal per day; exits as round 7; "
        "IS gate (rules 8, 9, 11); holdout only after an IS pass")


def add_adx(days):
    """Attach ADX(14) per bar with Wilder smoothing, continuous across sessions."""
    n = 14
    prev = tr_s = pdm_s = mdm_s = adx = None
    for day in days:
        day.adx = []
        for _, _, h, l, c in day.bars:
            if prev is None:
                prev = (h, l, c)
                day.adx.append(None)
                continue
            ph, pl, pc = prev
            tr = max(h - l, abs(h - pc), abs(l - pc))
            up, dn = h - ph, pl - l
            pdm = up if (up > dn and up > 0) else 0.0
            mdm = dn if (dn > up and dn > 0) else 0.0
            if tr_s is None:
                tr_s, pdm_s, mdm_s = tr, pdm, mdm
            else:
                tr_s = tr_s - tr_s / n + tr
                pdm_s = pdm_s - pdm_s / n + pdm
                mdm_s = mdm_s - mdm_s / n + mdm
            pdi = 100 * pdm_s / tr_s if tr_s else 0.0
            mdi = 100 * mdm_s / tr_s if tr_s else 0.0
            dx = 100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0
            adx = dx if adx is None else (adx * (n - 1) + dx) / n
            day.adx.append(adx)
            prev = (h, l, c)


def _minute_of_day(clock):
    hh, mm = int(clock[:2]), int(clock[3:5])
    return hh * 60 + mm


def add_extras(days):
    """Attach EMA20 on 5m and the no-lookahead 15m / 60m bias per bar (True = bullish)."""
    k = 2 / 21
    ema5 = None
    for day in days:
        day.ema20 = []
        for _, _, _, _, c in day.bars:
            ema5 = c if ema5 is None else k * c + (1 - k) * ema5
            day.ema20.append(ema5)

    for tf in (15, 60):
        ema = None
        current_key = current_close = None
        completed_bias = None
        for day in days:
            out = []
            for bar in day.bars:
                start, close = bar[0], bar[4]
                clock = start[11:16]
                bucket = (day.date, (_minute_of_day(clock) - SESSION_OPEN_MIN) // tf)
                if current_key is not None and bucket != current_key:
                    ema = current_close if ema is None else k * current_close + (1 - k) * ema
                    completed_bias = current_close > ema
                current_key, current_close = bucket, close
                out.append(completed_bias)
            setattr(day, f"bias{tf}", out)


def s15(day, friction=FRICTION_POINTS):
    for i in range(len(day.bars)):
        clock = day.bars[i][0][11:16]
        if not WINDOW[0] <= clock <= WINDOW[1] or i < LOOKBACK or i < 3:
            continue
        _, o, h, l, c = day.bars[i]
        adx, adx3 = day.adx[i], day.adx[i - 3]
        if adx is None or adx3 is None or adx < ADX_MIN or adx <= adx3:
            continue
        b15, b60 = day.bias15[i], day.bias60[i]
        if b15 is None or b60 is None:
            continue
        hi20 = max(b[2] for b in day.bars[i - LOOKBACK:i])
        lo20 = min(b[3] for b in day.bars[i - LOOKBACK:i])
        if c > hi20 and c > day.ema20[i] and b15 and b60:
            return r7.walk(day, i, 1, c, l - 2, ema_exit=True, friction=friction)
        if c < lo20 and c < day.ema20[i] and not b15 and not b60:
            return r7.walk(day, i, -1, c, h + 2, ema_exit=True, friction=friction)
    return "no qualifying breakout"


def _constants():
    return {"friction_points": FRICTION_POINTS, "decay_points_per_hour": DECAY_POINTS_PER_HOUR,
            "adx_min": ADX_MIN, "lookback": LOOKBACK, "window": WINDOW,
            "is_window": [IS_START, IS_END], "holdout_window": [OOS_START, OOS_END],
            "max_risk": r7.MAX_RISK, "interpretations": __doc__.split("Interpretations")[1][:1500]}


def main() -> int:
    all_days = build_days()
    r7.add_indicators(all_days)
    add_adx(all_days)
    add_extras(all_days)
    is_days = [d for d in all_days if IS_START <= d.date <= IS_END]
    oos_days = [d for d in all_days if OOS_START <= d.date <= OOS_END]
    constants = _constants()

    fp_is = fingerprint(STAGE_IS, STRATEGY, window=[IS_START, IS_END], rule=RULE, extra=constants)
    run_id = write_manifest(STAGE_IS, extra=constants, fingerprints={STRATEGY: fp_is})
    r7.say(f"SCREEN ROUND 8 (pre-registered 2026-10-14)  IS {is_days[0].date} .. {is_days[-1].date} "
           f"({len(is_days)} sessions)")
    r7.say(f"Costs: {FRICTION_POINTS} pts + {DECAY_POINTS_PER_HOUR} pts/hour. {RULE}.")
    r7.say("=" * 100)
    trades, reasons = r7.run(s15, is_days, FRICTION_POINTS)
    is_passed, is_details = r7.report(f"{STRATEGY} IS", trades, reasons)
    record_assessment(STAGE_IS, {STRATEGY: is_passed}, {STRATEGY: fp_is}, run_id, {STRATEGY: is_details})
    r7.say()

    if not is_passed:
        r7.say("IS gate FAILED: holdout NOT run (protocol). Holdout remains unused.")
        _save()
        return 1

    if not oos_allowed(STAGE_IS, STRATEGY, fp_is):
        r7.say("Holdout refused: no recorded IS PASS with this fingerprint.")
        _save()
        return 2

    fp_oos = fingerprint(STAGE_OOS, STRATEGY, window=[OOS_START, OOS_END], rule=RULE, extra=constants)
    run_id = write_manifest(STAGE_OOS, extra=constants, fingerprints={STRATEGY: fp_oos})
    r7.say(f"HOLDOUT {oos_days[0].date} .. {oos_days[-1].date} ({len(oos_days)} sessions), one shot")
    trades, reasons = r7.run(s15, oos_days, FRICTION_POINTS)
    oos_passed, oos_details = r7.report(f"{STRATEGY} HOLDOUT", trades, reasons)
    record_assessment(STAGE_OOS, {STRATEGY: oos_passed}, {STRATEGY: fp_oos}, run_id, {STRATEGY: oos_details})
    r7.say(f"Final verdict {STRATEGY}: {'PASS (candidate only)' if oos_passed else 'fail'}")
    _save()
    return 0


def _save():
    (HISTORY_DIR / "reports" / "screen_round8.txt").write_text("\n".join(r7.OUT), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
