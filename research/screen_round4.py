"""Index screen of Codex candidates S11/S12 (docs/STRATEGY_LAB.md section 4).

Implements the Codex specification literally, under the round-4 protocol:
IS 2022-01-03 .. 2026-01-31 (2025-01 .. 2026-01 is already exposed and is NOT a
holdout), weekly block bootstrap (rule 8), stricter acceptance (rule 9),
fingerprint-bound verdicts (rule 12). No OOS mode: the later historical dates
are exposed; confirmation can only come from forward data.

Interpretations where the spec was silent (stated so Codex can check them):
* "Trades beyond H by at least 0.25 ATR" = candle high >= H + 0.25 x ATR(at that
  candle); "closes strictly inside (L, H)" = L < close < H.
* S12: the breakout bar AND the retest entry bar must both start in the entry
  window 09:45 .. 11:25. Within each retest bar the checks run in this order:
  deeper breach (cancel), close inside the range (cancel), valid retest (enter).
* Scheduled bars are clock slots (entry bar start + 5 minutes x k). A missing
  slot marks the path incomplete; incomplete trades are reported separately and
  the verdict requires >= 95% complete paths (rule 11).

    python -m research.screen_round4
"""

import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402
from research.evaluate import block_bootstrap  # noqa: E402
from research.manifest import fingerprint, record_assessment, write_manifest  # noqa: E402
from research.screen import DECAY_POINTS_PER_HOUR, FRICTION_POINTS, build_days  # noqa: E402

STAGE = "screen_round4"
IS_START, IS_END = "2022-01-03", "2026-01-31"
RULE = ("IS n>=80, >=30 ISO weeks, mean net points>0, weekly block bootstrap mean-R "
        "lower 95% bound>0, >=95% complete paths (rules 8, 9, 11)")
WINDOW = ("09:45", "11:25")
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def _clock(day, i):
    return day.bars[i][0][11:16]


def _at(day):
    return {bar[0][11:16]: i for i, bar in enumerate(day.bars)}


def _slot(start_ts, k):
    return (datetime.fromisoformat(start_ts) + timedelta(minutes=5 * k)).strftime("%H:%M")


def opening_range(day):
    index = _at(day)
    clocks = ["09:15", "09:20", "09:25", "09:30", "09:35", "09:40"]
    if any(c not in index for c in clocks):
        return None
    bars = [day.bars[index[c]] for c in clocks]
    high, low = max(b[2] for b in bars), min(b[3] for b in bars)
    return high, low, (high + low) / 2


def walk(day, entry_i, direction, entry, stop, target, max_bars, friction=FRICTION_POINTS):
    """Exit from the next scheduled bar at stop (first) / target, else the close of
    the max_bars-th scheduled bar. Returns the trade, flagging missing slots."""
    index = _at(day)
    risk = (entry - stop) * direction
    if risk <= 0:
        return None
    missing, exit_price, how, exit_clock = 0, None, "TIME", None
    for k in range(1, max_bars + 1):
        clock = _slot(day.bars[entry_i][0], k)
        if clock not in index:
            missing += 1
            continue
        _, o, h, l, c = day.bars[index[clock]]
        if direction > 0:
            if l <= stop:
                exit_price, how = min(o, stop), "STOP"
            elif h >= target:
                exit_price, how = target, "TARGET"
        else:
            if h >= stop:
                exit_price, how = max(o, stop), "STOP"
            elif l <= target:
                exit_price, how = target, "TARGET"
        if exit_price is None and k == max_bars:
            exit_price = c
        if exit_price is not None:
            exit_clock = clock
            break
    if exit_price is None:
        return dict(day=day.date, incomplete=True, missing=missing, unresolved=True)
    held = (datetime.fromisoformat(f"{day.date}T{exit_clock}") -
            datetime.fromisoformat(day.bars[entry_i][0][:16])).total_seconds() / 3600
    gross = (exit_price - entry) * direction
    net = gross - friction - DECAY_POINTS_PER_HOUR * held
    return dict(day=day.date, time=_clock(day, entry_i), exit_time=exit_clock,
                direction="LONG" if direction > 0 else "SHORT", entry=entry, stop=stop,
                target=target, exit=exit_price, how=how, hours=held, gross=gross, net=net,
                R=net / risk, risk=risk, incomplete=missing > 0, missing=missing,
                unresolved=False)


def s11(day, friction=FRICTION_POINTS):
    rng = opening_range(day)
    if rng is None:
        return "missing opening range"
    high, low, mid = rng
    for i in range(len(day.bars)):
        if not WINDOW[0] <= _clock(day, i) <= WINDOW[1]:
            continue
        _, o, h, l, c = day.bars[i]
        atr = day.atr[i]
        if atr is None or atr <= 0:
            return "no ATR"
        inside = low < c < high
        short = h >= high + 0.25 * atr and inside
        long = l <= low - 0.25 * atr and inside
        if short and long:
            return "ambiguous rejection candle"
        if not (short or long):
            continue
        direction = -1 if short else 1
        stop = h + 0.25 * atr if short else l - 0.25 * atr
        risk = (c - stop) * direction
        reward = (mid - c) * direction
        if risk <= 0 or reward <= 0 or reward / risk < 1.5:
            return "target not in direction or reward/risk < 1.5"
        return walk(day, i, direction, c, stop, mid, 10, friction)
    return "no rejection"


def s12(day, friction=FRICTION_POINTS):
    rng = opening_range(day)
    if rng is None:
        return "missing opening range"
    high, low, _ = rng
    index = _at(day)
    for i in range(len(day.bars)):
        if not WINDOW[0] <= _clock(day, i) <= WINDOW[1]:
            continue
        c, atr = day.bars[i][4], day.atr[i]
        if atr is None or atr <= 0:
            return "no ATR"
        if c > high + 0.25 * atr:
            direction = 1
        elif c < low - 0.25 * atr:
            direction = -1
        else:
            continue
        frozen = atr
        for k in range(1, 4):
            clock = _slot(day.bars[i][0], k)
            if clock not in index:
                return "missing bar during retest"
            if clock > WINDOW[1]:
                return "retest would fall outside the entry window"
            j = index[clock]
            _, o, h, l, close = day.bars[j]
            if direction > 0:
                if l < high - 0.5 * frozen:
                    return "deeper breach"
                if close <= high:
                    return "closed back inside before a valid retest"
                if l <= high:
                    return walk(day, j, 1, close, l - 0.25 * frozen,
                                close + 2 * (close - (l - 0.25 * frozen)), 12, friction)
            else:
                if h > low + 0.5 * frozen:
                    return "deeper breach"
                if close >= low:
                    return "closed back inside before a valid retest"
                if h >= low:
                    stop = h + 0.25 * frozen
                    return walk(day, j, -1, close, stop, close - 2 * (stop - close), 12, friction)
        return "no retest within three bars"
    return "no breakout"


def report(name, trades, reasons):
    complete = [t for t in trades if not t["incomplete"]]
    coverage = len(complete) / len(trades) if trades else 0.0
    if not complete:
        say(f"{name}: no complete trades. reasons: {dict(reasons)}")
        return False, {}
    mean_r, lo, hi, weeks, n, status = block_bootstrap(complete, value="R")
    nets = [t["net"] for t in complete]
    running = peak = drawdown = 0.0
    for t in sorted(complete, key=lambda t: (t["day"], t["time"])):
        running += t["net"]
        peak = max(peak, running)
        drawdown = min(drawdown, running - peak)
    exits = defaultdict(int)
    for t in complete:
        exits[t["how"]] += 1
    passed = (n >= 80 and weeks >= 30 and statistics.fmean(nets) > 0 and status == "OK"
              and lo > 0 and coverage >= 0.95)
    say(f"{name}: n={n} weeks={weeks} win {sum(x > 0 for x in nets) / n * 100:.1f}%  "
        f"mean net {statistics.fmean(nets):+.2f} pts  total {sum(nets):+.0f} pts  "
        f"mean R {mean_r:+.3f} [{lo:+.3f},{hi:+.3f}] ({status})")
    say(f"    coverage {len(complete)}/{len(trades)} complete ({coverage * 100:.1f}%)  "
        f"max drawdown {drawdown:+.0f} pts  worst trade {min(nets):+.1f} pts  exits {dict(exits)}")
    say(f"    no-trade reasons: {dict(reasons)}")
    say(f"    verdict: {'PASS (candidate only)' if passed else 'fail'}")
    return passed, {"n": n, "weeks": weeks, "mean_R": mean_r, "low": lo, "coverage": coverage}


def main() -> int:
    days = [d for d in build_days() if IS_START <= d.date <= IS_END]
    rules = {"S11": s11, "S12": s12}
    constants = {"friction_points": FRICTION_POINTS, "decay_points_per_hour": DECAY_POINTS_PER_HOUR,
                 "window": WINDOW, "interpretations": __doc__.split("Interpretations")[1][:900]}
    prints = {name: fingerprint(STAGE, name, window=[IS_START, IS_END], rule=RULE, extra=constants)
              for name in rules}
    run_id = write_manifest(STAGE, extra=constants, fingerprints=prints)
    say(f"SCREEN ROUND 4 (Codex S11/S12)  IS {days[0].date} .. {days[-1].date}  ({len(days)} sessions)")
    say(f"Costs: {FRICTION_POINTS} pts + {DECAY_POINTS_PER_HOUR} pts/hour. {RULE}.")
    say("2025-01 .. 2026-01 is EXPOSED (rule 10): a pass here is a candidate, not evidence.")
    say("=" * 100)
    verdicts, details = {}, {}
    for name, rule in rules.items():
        for label, friction in (("", FRICTION_POINTS), (" (doubled friction)", FRICTION_POINTS * 2)):
            trades, reasons = [], defaultdict(int)
            for day in days:
                result = rule(day, friction)
                if isinstance(result, str):
                    reasons[result] += 1
                elif result is None:
                    reasons["non-positive risk"] += 1
                elif result.get("unresolved"):
                    reasons["unresolved path"] += 1
                else:
                    trades.append(result)
            passed, info = report(name + label, trades, reasons)
            if not label:
                verdicts[name], details[name] = passed, info
    record_assessment(STAGE, verdicts, prints, run_id, details)
    say()
    say(f"Passed IS: {[k for k, ok in verdicts.items() if ok] or 'none'}")
    (HISTORY_DIR / "reports" / "screen_round4.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
