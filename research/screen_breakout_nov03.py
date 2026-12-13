"""Index screen of two chart-read setups from 30 Oct / 2 Nov 2026 (post-hoc, registered
3 Nov 2026 before any result). Protocol and costs as round 7: IS 2022-01-03 .. 2026-01-31,
4 pts + 5 pts/hour, weekly block bootstrap, >=95% complete paths. No OOS mode.

B1 BRK (level breakout). Levels: the opening-range high/low (09:15-09:25 bars) and
confirmed swing highs/lows (a bar high not exceeded by the two bars on either side; usable
from the bar after the one that confirms it). Signal: a 5m close beyond a level whose
previous close was not beyond it; each level fires once. Long above highs, short below lows.
B2 FBD (failed break). Same levels. Signal: a bar trades beyond a level and closes back
inside it (sweep and reclaim). Long after a failed break of a low, short after a failed
break of a high.

Both: signals on bars 09:30..14:30; entry at the NEXT bar's open; stop at the signal bar's
low (long) / high (short) for B1, at the sweep extreme for B2; target 1.5 x risk; 15:10 hard
exit; one position at a time (a signal while a trade is open is skipped); risk above 60 pts
skipped (round 7 walk). Exits checked within bars, stop first.

    python -m research.screen_breakout_nov03
"""

import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402
from research.manifest import fingerprint, record_assessment, write_manifest  # noqa: E402
from research.screen import DECAY_POINTS_PER_HOUR, FRICTION_POINTS, build_days  # noqa: E402
from research import screen_round7 as r7  # noqa: E402

STAGE = "screen_breakout_nov03"
IS_START, IS_END = "2022-01-03", "2026-01-31"
RULE = r7.RULE
WINDOW = ("09:30", "14:30")
TARGET_R = 1.5


def levels_at(day, i, highs, lows):
    """Levels known at the close of bar i: OR high/low plus confirmed swings."""
    found_h, found_l = [("OR_HIGH", 0, highs[0])], [("OR_LOW", 0, lows[0])]
    for j in range(5, i - 2):            # swing bar j confirmed by bar j+2 (closed before i)
        if highs[j] == max(highs[j - 2:j + 3]):
            found_h.append(("SWING_HIGH", j, highs[j]))
        if lows[j] == min(lows[j - 2:j + 3]):
            found_l.append(("SWING_LOW", j, lows[j]))
    return found_h, found_l


def signals(day, kind):
    bars = day.bars
    index = {bar[0][11:16]: i for i, bar in enumerate(bars)}
    if any(c not in index for c in ("09:15", "09:20", "09:25")):
        return "missing opening range"
    first = index["09:15"]
    rng = bars[first:first + 3]
    o_high, o_low = max(b[2] for b in rng), min(b[3] for b in rng)
    highs = [o_high] + [b[2] for b in bars[first:]]
    lows = [o_low] + [b[3] for b in bars[first:]]
    # highs/lows are offset by one (slot 0 = opening range); bar k of the day is k + 1.
    used, out = set(), []
    for k in range(first + 1, len(bars) - 1):
        clock = r7._clock(day, k)
        if not WINDOW[0] <= clock <= WINDOW[1]:
            continue
        _, o, h, l, c = bars[k]
        pc = bars[k - 1][4]
        hs, ls = levels_at(day, k - first + 1, highs, lows)
        if kind == "BRK":
            for name, j, lv in hs:
                if (name, j) not in used and c > lv >= pc:
                    used.add((name, j)); out.append((k, 1, l)); break
            else:
                for name, j, lv in ls:
                    if (name, j) not in used and c < lv <= pc:
                        used.add((name, j)); out.append((k, -1, h)); break
        else:
            for name, j, lv in ls:
                if (name, j) not in used and l < lv < c:
                    used.add((name, j)); out.append((k, 1, l)); break
            else:
                for name, j, lv in hs:
                    if (name, j) not in used and h > lv > c:
                        used.add((name, j)); out.append((k, -1, h)); break
    return out


def rule(kind):
    def run_day(day, friction):
        found = signals(day, kind)
        if isinstance(found, str):
            return found
        trades, busy_until = [], ""
        for k, direction, stop in found:
            if r7._clock(day, k) < busy_until or k + 1 >= len(day.bars):
                continue
            entry = day.bars[k + 1][1]
            risk = (entry - stop) * direction
            result = r7.walk(day, k + 1, direction, entry, stop,
                             target=entry + direction * TARGET_R * risk if risk > 0 else None,
                             friction=friction)
            # walk() starts at the bar after entry_i; the entry bar itself is checked here.
            if isinstance(result, dict) and not result.get("unresolved"):
                _, eo, eh, el, ec = day.bars[k + 1]
                hit_stop = el <= stop if direction > 0 else eh >= stop
                hit_target = (eh >= entry + TARGET_R * risk) if direction > 0 else (el <= entry - TARGET_R * risk)
                if hit_stop or hit_target:
                    exit_price = stop if hit_stop else entry + direction * TARGET_R * risk
                    gross = (exit_price - entry) * direction
                    net = gross - friction - DECAY_POINTS_PER_HOUR * (5 / 60)
                    result = dict(result, exit=exit_price, how="STOP" if hit_stop else "TARGET",
                                  exit_time=r7._clock(day, k + 1), hours=5 / 60, gross=gross, net=net,
                                  R=net / risk, gross_R=gross / risk)
                trades.append(result)
                busy_until = result["exit_time"]
            else:
                trades.append(result)           # unresolved path, or a risk refusal (str)
        return trades or "no signal"
    return run_day


def run(rule_fn, days, friction):
    trades, reasons = [], defaultdict(int)
    for day in days:
        result = rule_fn(day, friction)
        if isinstance(result, str):
            reasons[result] += 1
            continue
        for t in result:
            if isinstance(t, str):
                reasons[t] += 1
            elif t.get("unresolved"):
                reasons["unresolved path"] += 1
            else:
                trades.append(t)
    return trades, reasons


def main() -> int:
    all_days = build_days()
    r7.add_indicators(all_days)
    days = [d for d in all_days if IS_START <= d.date <= IS_END]
    rules = {"B1_BRK": rule("BRK"), "B2_FBD": rule("FBD")}
    constants = {"friction_points": FRICTION_POINTS, "decay_points_per_hour": DECAY_POINTS_PER_HOUR,
                 "window": WINDOW, "target_r": TARGET_R, "max_risk": r7.MAX_RISK,
                 "spec": __doc__[:1500]}
    prints = {name: fingerprint(STAGE, name, window=[IS_START, IS_END], rule=RULE, extra=constants)
              for name in rules}
    run_id = write_manifest(STAGE, extra=constants, fingerprints=prints)
    r7.OUT.clear()
    say = r7.say
    say(f"SCREEN breakout / failed-break (post-hoc, 30 Oct + 2 Nov charts)  IS {days[0].date} .. "
        f"{days[-1].date} ({len(days)} sessions)")
    say(f"Costs: {FRICTION_POINTS} pts + {DECAY_POINTS_PER_HOUR} pts/hour. {RULE}.")
    say("=" * 100)
    verdicts, details = {}, {}
    for name, fn in rules.items():
        trades, reasons = run(fn, days, FRICTION_POINTS)
        verdicts[name], details[name] = r7.report(name, trades, reasons)
        for side in ("LONG", "SHORT"):
            r7.report(f"  {name} {side} only (descriptive)",
                      [t for t in trades if t["direction"] == side], reasons, verdict=False)
        for start, end in (("09:30", "10:55"), ("11:00", "12:55"), ("13:00", "14:30")):
            r7.report(f"  {name} entries {start}-{end} (descriptive)",
                      [t for t in trades if start <= t["time"] <= end], reasons, verdict=False)
        doubled, _ = run(fn, days, FRICTION_POINTS * 2)
        r7.report(f"  {name} doubled friction (descriptive)", doubled, reasons, verdict=False)
        say()
    record_assessment(STAGE, verdicts, prints, run_id, details)
    say(f"Passed IS: {[k for k, ok in verdicts.items() if ok] or 'none'}")
    (HISTORY_DIR / "reports" / f"{STAGE}.txt").write_text("\n".join(r7.OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
