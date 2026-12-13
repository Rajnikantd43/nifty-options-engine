"""Index screen of round 7 (docs/STRATEGY_LAB.md section 4): S13 ORB-trend and
S14 VWAP-Supertrend pullback, the two setups read off the 2026-10-09 chart (post-hoc).

Protocol as round 4: IS 2022-01-03 .. 2026-01-31, costs 4 pts + 5 pts/hour, weekly
block bootstrap (rule 8), stricter acceptance (rule 9), complete-path coverage
(rule 11), fingerprint-bound verdicts (rule 12). No OOS mode (later dates exposed).

Interpretations where the spec was silent (stated for review):
* Indicators are computed over every regular-session bar of every loaded day in
  date order (continuous across sessions), before the IS window is cut.
* Supertrend follows TradingView ta.supertrend: band locking uses the previous
  close; direction compares the close with the CURRENT bar's locked band.
* After entry, bars are scheduled clock slots (entry start + 5 min x k) up to the
  15:10 bar. Within each bar: stop (intrabar, first), then target (S14, intrabar),
  then the EMA9 close exit (S13), then the 15:10 hard exit. A missing slot marks
  the path incomplete; an incomplete path that never reaches an exit is unresolved.
* Hours held = exit bar start - entry bar start (entry and exit both at a close).

    python -m research.screen_round7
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

STAGE = "screen_round7"
IS_START, IS_END = "2022-01-03", "2026-01-31"
RULE = ("IS n>=80, >=30 ISO weeks, mean net points>0, weekly block bootstrap mean-R "
        "lower 95% bound>0, >=95% complete paths (rules 8, 9, 11)")
HARD_EXIT = "15:10"
MAX_RISK = 60.0
S13_WINDOW = ("09:30", "10:55")
S14_WINDOW = ("10:30", "14:25")
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def add_indicators(days):
    """Attach per-bar EMA9, EMA21, Supertrend(10,3) line + direction and RSI14."""
    a9, a21 = 2 / 10, 2 / 22
    e9 = e21 = atr10 = up_prev = dn_prev = st_prev = prev_close = None
    direction = 1
    gain = loss = None
    for day in days:
        day.ema9, day.ema21, day.st, day.st_up, day.rsi = [], [], [], [], []
        for _, o, h, l, c in day.bars:
            e9 = c if e9 is None else a9 * c + (1 - a9) * e9
            e21 = c if e21 is None else a21 * c + (1 - a21) * e21
            tr = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
            atr10 = tr if atr10 is None else (atr10 * 9 + tr) / 10
            hl2 = (h + l) / 2
            up, dn = hl2 - 3 * atr10, hl2 + 3 * atr10
            if up_prev is not None:
                up = up if (up > up_prev or prev_close < up_prev) else up_prev
                dn = dn if (dn < dn_prev or prev_close > dn_prev) else dn_prev
                if st_prev == dn_prev:
                    direction = -1 if c > dn else 1
                else:
                    direction = 1 if c < up else -1
            line = up if direction == -1 else dn
            if prev_close is not None:
                change = c - prev_close
                g, lo = max(change, 0.0), max(-change, 0.0)
                gain = g if gain is None else (gain * 13 + g) / 14
                loss = lo if loss is None else (loss * 13 + lo) / 14
            rsi = None if gain is None else (100.0 if loss == 0 else 100 - 100 / (1 + gain / loss))
            day.ema9.append(e9)
            day.ema21.append(e21)
            day.st.append(line)
            day.st_up.append(direction == -1)
            day.rsi.append(rsi)
            up_prev, dn_prev, st_prev, prev_close = up, dn, line, c


def _clock(day, i):
    return day.bars[i][0][11:16]


def _slot(start_ts, k):
    return (datetime.fromisoformat(start_ts) + timedelta(minutes=5 * k)).strftime("%H:%M")


def walk(day, entry_i, direction, entry, stop, target=None, ema_exit=False, friction=FRICTION_POINTS):
    risk = (entry - stop) * direction
    if risk <= 0:
        return "non-positive risk"
    if risk > MAX_RISK:
        return "risk above 60 pts"
    index = {bar[0][11:16]: i for i, bar in enumerate(day.bars)}
    missing, exit_price, how, exit_clock = 0, None, None, None
    k = 0
    while True:
        k += 1
        clock = _slot(day.bars[entry_i][0], k)
        if clock > HARD_EXIT:
            break
        if clock not in index:
            missing += 1
            continue
        j = index[clock]
        _, o, h, l, c = day.bars[j]
        if direction > 0:
            if l <= stop:
                exit_price, how = min(o, stop), "STOP"
            elif target is not None and h >= target:
                exit_price, how = target, "TARGET"
            elif ema_exit and c < day.ema9[j]:
                exit_price, how = c, "EMA9"
        else:
            if h >= stop:
                exit_price, how = max(o, stop), "STOP"
            elif target is not None and l <= target:
                exit_price, how = target, "TARGET"
            elif ema_exit and c > day.ema9[j]:
                exit_price, how = c, "EMA9"
        if exit_price is None and clock == HARD_EXIT:
            exit_price, how = c, "TIME"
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
                R=net / risk, gross_R=gross / risk, risk=risk, incomplete=missing > 0,
                missing=missing, unresolved=False)


def s13(day, friction=FRICTION_POINTS):
    index = {bar[0][11:16]: i for i, bar in enumerate(day.bars)}
    if any(c not in index for c in ("09:15", "09:20", "09:25")):
        return "missing opening range"
    rng = [day.bars[index[c]] for c in ("09:15", "09:20", "09:25")]
    high, low = max(b[2] for b in rng), min(b[3] for b in rng)
    for i in range(len(day.bars)):
        if not S13_WINDOW[0] <= _clock(day, i) <= S13_WINDOW[1]:
            continue
        _, o, h, l, c = day.bars[i]
        vwap, up = day.vwap[i], day.st_up[i]
        if c > high and c > vwap and up:
            return walk(day, i, 1, c, l - 2, ema_exit=True, friction=friction)
        if c < low and c < vwap and not up:
            return walk(day, i, -1, c, h + 2, ema_exit=True, friction=friction)
    return "no qualifying breakout"


def s14(day, friction=FRICTION_POINTS):
    for i in range(len(day.bars)):
        if not S14_WINDOW[0] <= _clock(day, i) <= S14_WINDOW[1]:
            continue
        _, o, h, l, c = day.bars[i]
        vwap, st, up, rsi = day.vwap[i], day.st[i], day.st_up[i], day.rsi[i]
        if rsi is None or not 40 <= rsi <= 60:
            continue
        if up and day.ema9[i] > day.ema21[i] and l <= max(vwap, st) + 10 \
                and c > vwap and c > st and c > o:
            stop = min(vwap, st) - 8
            return walk(day, i, 1, c, stop, target=c + 3 * (c - stop), friction=friction)
        if not up and day.ema9[i] < day.ema21[i] and h >= min(vwap, st) - 10 \
                and c < vwap and c < st and c < o:
            stop = max(vwap, st) + 8
            return walk(day, i, -1, c, stop, target=c - 3 * (stop - c), friction=friction)
    return "no qualifying pullback"


def report(name, trades, reasons, verdict=True):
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
    say(f"    gross mean {statistics.fmean(t['gross'] for t in complete):+.2f} pts  "
        f"gross mean R {statistics.fmean(t['gross_R'] for t in complete):+.3f}  "
        f"avg risk {statistics.fmean(t['risk'] for t in complete):.1f} pts  "
        f"avg hold {statistics.fmean(t['hours'] for t in complete) * 60:.0f} min")
    say(f"    coverage {len(complete)}/{len(trades)} complete ({coverage * 100:.1f}%)  "
        f"max drawdown {drawdown:+.0f} pts  worst trade {min(nets):+.1f} pts  exits {dict(exits)}")
    if verdict:
        say(f"    no-trade reasons: {dict(reasons)}")
        say(f"    verdict: {'PASS (candidate only)' if passed else 'fail'}")
    return passed, {"n": n, "weeks": weeks, "mean_R": mean_r, "low": lo, "coverage": coverage}


def run(rule, days, friction):
    trades, reasons = [], defaultdict(int)
    for day in days:
        result = rule(day, friction)
        if isinstance(result, str):
            reasons[result] += 1
        elif result.get("unresolved"):
            reasons["unresolved path"] += 1
        else:
            trades.append(result)
    return trades, reasons


def main() -> int:
    all_days = build_days()
    add_indicators(all_days)
    days = [d for d in all_days if IS_START <= d.date <= IS_END]
    rules = {"S13": s13, "S14": s14}
    constants = {"friction_points": FRICTION_POINTS, "decay_points_per_hour": DECAY_POINTS_PER_HOUR,
                 "s13_window": S13_WINDOW, "s14_window": S14_WINDOW, "max_risk": MAX_RISK,
                 "interpretations": __doc__.split("Interpretations")[1][:1200]}
    prints = {name: fingerprint(STAGE, name, window=[IS_START, IS_END], rule=RULE, extra=constants)
              for name in rules}
    run_id = write_manifest(STAGE, extra=constants, fingerprints=prints)
    say(f"SCREEN ROUND 7 (post-hoc, 9-Oct chart setups)  IS {days[0].date} .. {days[-1].date}  "
        f"({len(days)} sessions)")
    say(f"Costs: {FRICTION_POINTS} pts + {DECAY_POINTS_PER_HOUR} pts/hour. {RULE}.")
    say("2025-01 .. 2026-01 is EXPOSED (rule 10): a pass here is a candidate, not evidence.")
    say("=" * 100)
    verdicts, details = {}, {}
    for name, rule in rules.items():
        trades, reasons = run(rule, days, FRICTION_POINTS)
        verdicts[name], details[name] = report(name, trades, reasons)
        for side in ("LONG", "SHORT"):
            report(f"  {name} {side} only (descriptive)", [t for t in trades if t["direction"] == side],
                   reasons, verdict=False)
        doubled, _ = run(rule, days, FRICTION_POINTS * 2)
        report(f"  {name} doubled friction (descriptive)", doubled, reasons, verdict=False)
        say()
    record_assessment(STAGE, verdicts, prints, run_id, details)
    say(f"Passed IS: {[k for k, ok in verdicts.items() if ok] or 'none'}")
    (HISTORY_DIR / "reports" / "screen_round7.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
