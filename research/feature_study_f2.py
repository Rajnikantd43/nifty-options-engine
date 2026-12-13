"""Feature study F2 (pre-registered in docs/STRATEGY_LAB.md, 2026-10-12): do VOLUME and
OPEN-INTEREST versions of the advanced concepts predict NIFTY moves beyond option cost?

F1 tested price-only FVG / supply-demand / sweeps on the index (which has no volume)
and found coin flips. This uses NIFTY monthly FUTURES 5m bars with real volume and OI.

    python -m research.feature_study_f2

Every feature sees only bars that have closed at or before the signal bar. The
outcome is the futures move in the signal direction exactly +30 and +60 minutes
later in the same session and contract; missing bars exclude the event.
"""

import csv
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402
from research.evaluate import block_bootstrap  # noqa: E402
from research.manifest import fingerprint, write_manifest  # noqa: E402

STAGE = "feature_study_f2_v1"
IS_START, IS_END = "2024-08-22", "2026-01-31"
COST_POINTS = 9.0
ROLL_DAYS = 3
CLOCK = ("09:45", "14:10")
BUCKET = 10.0
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


# ------------------------------------------------------------------ data
def load_series():
    folder = HISTORY_DIR / "futures"
    contracts = json.loads((folder / "contracts.json").read_text(encoding="utf-8"))
    by_contract = {}
    for expiry in contracts:
        path = folder / f"NIFTY_FUT_{expiry}.csv"
        if not path.exists():
            continue
        days = defaultdict(list)
        with open(path, newline="", encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                t = datetime.fromisoformat(r["timestamp"])
                days[t.date()].append(dict(t=t, o=float(r["open"]), h=float(r["high"]), l=float(r["low"]),
                                           c=float(r["close"]), v=float(r["volume"]), oi=float(r["oi"]),
                                           contract=expiry))
        if days:
            by_contract[date.fromisoformat(expiry)] = days
    all_days = sorted({d for days in by_contract.values() for d in days})
    series = {}
    for d in all_days:
        eligible = sorted(e for e, days in by_contract.items()
                          if (e - d).days >= ROLL_DAYS and len(days.get(d, [])) >= 60)
        if eligible:
            series[d] = sorted(by_contract[eligible[0]][d], key=lambda b: b["t"])
    return series


def value_area(bars):
    volume = defaultdict(float)
    for b in bars:
        volume[round(((b["h"] + b["l"] + b["c"]) / 3) / BUCKET) * BUCKET] += b["v"]
    if not volume:
        return None
    levels = sorted(volume)
    poc = max(levels, key=lambda p: volume[p])
    total, inside = sum(volume.values()), volume[poc]
    lo = hi = levels.index(poc)
    while inside < 0.7 * total and (lo > 0 or hi < len(levels) - 1):
        down = volume[levels[lo - 1]] if lo > 0 else -1
        up = volume[levels[hi + 1]] if hi < len(levels) - 1 else -1
        if up >= down:
            hi += 1
            inside += up
        else:
            lo -= 1
            inside += down
    return levels[lo] - BUCKET / 2, levels[hi] + BUCKET / 2


# ---------------------------------------------------------------- events
def build():
    series = load_series()
    days = sorted(series)
    events, baseline, incomplete = defaultdict(list), [], defaultdict(int)
    atr, prev_close, prev_contract = None, None, None
    recent_vol = []
    slot_history = defaultdict(list)          # "HH:MM" -> volumes of prior sessions
    previous_day_bars = None
    for d in days:
        bars = series[d]
        day = d.isoformat()
        at = {b["t"]: k for k, b in enumerate(bars)}
        # per-bar context computed from closed bars only
        atrs, med_vol, tod_med = [], [], []
        for b in bars:
            if prev_close is None or b["contract"] != prev_contract:
                tr = b["h"] - b["l"]
            else:
                tr = max(b["h"] - b["l"], abs(b["h"] - prev_close), abs(b["l"] - prev_close))
            atr = tr if atr is None else (atr * 13 + tr) / 14
            atrs.append(atr)
            med_vol.append(statistics.median(recent_vol[-20:]) if len(recent_vol) >= 10 else None)
            slot = b["t"].strftime("%H:%M")
            history = slot_history[slot][-20:]
            tod_med.append(statistics.median(history) if len(history) >= 10 else None)
            recent_vol.append(b["v"])
            prev_close, prev_contract = b["c"], b["contract"]
        for b in bars:
            slot_history[b["t"].strftime("%H:%M")].append(b["v"])

        va = value_area(previous_day_bars) if previous_day_bars else None
        previous_day_bars = bars
        found = defaultdict(list)                 # bar index -> [(name, direction)]
        fvgs, impulses = [], []
        orb_done = va_reentry_done = va_accept_done = False
        or_high = max((b["h"] for b in bars if b["t"].strftime("%H:%M") < "09:45"), default=None)
        or_low = min((b["l"] for b in bars if b["t"].strftime("%H:%M") < "09:45"), default=None)
        day_open = bars[0]["o"]
        opened_above = va is not None and day_open > va[1]
        opened_below = va is not None and day_open < va[0]
        opened_inside = va is not None and not opened_above and not opened_below
        oi_state = {"buildup": None, "unwind": None}
        for k, b in enumerate(bars):
            clock = b["t"].strftime("%H:%M")
            mv = med_vol[k]
            # --- FVG family (zones from any bar of the day)
            for z in fvgs:
                if not z["alive"]:
                    continue
                if z["side"] > 0 and b["c"] < z["lo"]:
                    found[k].append(("ifvg", -1)); z["alive"] = False
                elif z["side"] < 0 and b["c"] > z["hi"]:
                    found[k].append(("ifvg", +1)); z["alive"] = False
                elif not z["retested"] and k > z["k"]:
                    if z["side"] > 0 and b["l"] <= z["hi"] and b["c"] > z["hi"] and mv and b["v"] >= mv:
                        found[k].append(("fvg_retest_vol", +1)); z["retested"] = True
                    elif z["side"] < 0 and b["h"] >= z["lo"] and b["c"] < z["lo"] and mv and b["v"] >= mv:
                        found[k].append(("fvg_retest_vol", -1)); z["retested"] = True
            if k >= 2:
                a, m = bars[k - 2], bars[k - 1]
                if a["h"] < b["l"]:
                    fvgs.append(dict(side=+1, lo=a["h"], hi=b["l"], k=k, alive=True, retested=False))
                    if med_vol[k - 1] and m["v"] >= 1.5 * med_vol[k - 1]:
                        found[k].append(("vol_fvg", +1))
                elif a["l"] > b["h"]:
                    fvgs.append(dict(side=-1, lo=b["h"], hi=a["l"], k=k, alive=True, retested=False))
                    if med_vol[k - 1] and m["v"] >= 1.5 * med_vol[k - 1]:
                        found[k].append(("vol_fvg", -1))
            # --- relative-volume ORB (first breakout only)
            if not orb_done and clock >= "09:45" and or_high is not None and tod_med[k]:
                if b["c"] > or_high and b["v"] >= 2 * tod_med[k]:
                    found[k].append(("rvol_orb", +1)); orb_done = True
                elif b["c"] < or_low and b["v"] >= 2 * tod_med[k]:
                    found[k].append(("rvol_orb", -1)); orb_done = True
            # --- OI regimes, fresh signals only
            if k >= 3 and bars[k - 3]["oi"] > 0 and atrs[k]:
                doi = (b["oi"] - bars[k - 3]["oi"]) / bars[k - 3]["oi"] * 100
                dpx = (b["c"] - bars[k - 3]["c"]) / atrs[k]
                build = (+1 if dpx >= 0.5 else -1 if dpx <= -0.5 else None) if doi >= 0.5 else None
                unwind = (+1 if dpx >= 0.5 else -1 if dpx <= -0.5 else None) if doi <= -0.5 else None
                if build is not None and oi_state["buildup"] != build:
                    found[k].append(("oi_buildup", build))
                if unwind is not None and oi_state["unwind"] != unwind:
                    found[k].append(("oi_unwind", unwind))
                oi_state = {"buildup": build, "unwind": unwind}
            # --- value area (prior day)
            if va is not None:
                val, vah = va
                if not va_reentry_done and (opened_above and b["c"] < vah):
                    found[k].append(("va_reentry", -1)); va_reentry_done = True
                elif not va_reentry_done and (opened_below and b["c"] > val):
                    found[k].append(("va_reentry", +1)); va_reentry_done = True
                if opened_inside and not va_accept_done and k >= 1:
                    p = bars[k - 1]
                    if p["c"] > vah and b["c"] > vah:
                        found[k].append(("va_acceptance", +1)); va_accept_done = True
                    elif p["c"] < val and b["c"] < val:
                        found[k].append(("va_acceptance", -1)); va_accept_done = True
            # --- volume climax / absorption at the day's extreme
            if mv and b["v"] >= 3 * mv and (b["h"] - b["l"]) > 0 and abs(b["c"] - b["o"]) <= 0.3 * (b["h"] - b["l"]) and k > 0:
                if b["h"] > max(x["h"] for x in bars[:k]):
                    found[k].append(("vol_climax", -1))
                elif b["l"] < min(x["l"] for x in bars[:k]):
                    found[k].append(("vol_climax", +1))
            # --- volume-impulse supply/demand: first retest of the base
            for z in impulses:
                if z["alive"] and k > z["k"] and b["l"] <= z["hi"] and b["h"] >= z["lo"]:
                    found[k].append(("vol_impulse_sd", z["side"])); z["alive"] = False
            if k >= 1 and atrs[k] and mv and (b["h"] - b["l"]) >= 1.5 * atrs[k] and b["v"] >= 2 * mv and b["c"] != b["o"]:
                base = bars[k - 1]
                impulses.append(dict(side=1 if b["c"] > b["o"] else -1, lo=base["l"], hi=base["h"], k=k, alive=True))

        for k, b in enumerate(bars):
            clock = b["t"].strftime("%H:%M")
            if not CLOCK[0] <= clock <= CLOCK[1]:
                continue
            j6, j12 = at.get(b["t"] + timedelta(minutes=30)), at.get(b["t"] + timedelta(minutes=60))
            if j6 is None or j12 is None:
                for name, _ in found.get(k, []):
                    incomplete[name] += 1
                continue
            m6, m12 = bars[j6]["c"] - b["c"], bars[j12]["c"] - b["c"]
            baseline.append((day, abs(m12)))
            for name, direction in found.get(k, []):
                events[name].append(dict(day=day, pts6=direction * m6, pts12=direction * m12,
                                         atr12=direction * m12 / atrs[k] if atrs[k] else 0.0))
    return events, baseline, incomplete, days


def table(events, start, end, title):
    say(title)
    say(f"{'feature':<17}{'n':>6}{'weeks':>7}{'hit60':>8}{'mean 30m':>10}{'mean 60m':>10}"
        f"{'  60m CI (pts)':>22}{'mean ATR':>10}  verdict")
    passed = []
    for name in sorted(events, key=lambda k: -len(events[k])):
        rows = [r for r in events[name] if start <= r["day"] <= end]
        if len(rows) < 5:
            say(f"{name:<17}{len(rows):>6}  too few events")
            continue
        mean, lo, hi, weeks, n, status = block_bootstrap(rows, value="pts12")
        hit = sum(r["pts12"] > 0 for r in rows) / n * 100
        ok = status == "OK" and mean > COST_POINTS and lo > COST_POINTS
        verdict = "PASS" if ok else ("positive, below cost" if mean > 0 else "no edge")
        if ok:
            passed.append(name)
        say(f"{name:<17}{n:>6}{weeks:>7}{hit:>7.1f}%{statistics.fmean(r['pts6'] for r in rows):>+10.2f}"
            f"{mean:>+10.2f}   [{lo:+7.2f},{hi:+7.2f}]{statistics.fmean(r['atr12'] for r in rows):>+10.3f}  {verdict}")
    return passed


def main() -> int:
    constants = {"cost_points": COST_POINTS, "roll_days": ROLL_DAYS, "clock": list(CLOCK), "bucket": BUCKET}
    run_id = write_manifest(STAGE, extra=constants, fingerprints={"F2": fingerprint(
        STAGE, "F2", window=[IS_START, IS_END],
        rule="IS mean 60m signed move > 9 pts and block-bootstrap low > 9; OOS only for IS passers",
        extra=constants)})
    events, baseline, incomplete, days = build()
    is_base = [m for d, m in baseline if IS_START <= d <= IS_END]
    say(f"FEATURE STUDY F2 v1 - volume/OI features on NIFTY FUTURES 5m (run {run_id[-12:]})")
    say(f"Sessions: {len(days)} ({days[0]} .. {days[-1]}); front month rolled {ROLL_DAYS} days before expiry.")
    say(f"Incomplete paths excluded: {dict(incomplete)}")
    say(f"IS unconditional |60m move|: median {statistics.median(is_base):.1f}, mean {statistics.fmean(is_base):.1f} pts. "
        f"Cost hurdle {COST_POINTS:.0f} pts. Signed move = in the signal's direction.")
    say("=" * 110)
    passed = table(events, IS_START, IS_END, f"IN-SAMPLE {IS_START} .. {IS_END}")
    say("=" * 110)
    say(f"IS passers judged out-of-sample: {passed or 'none'}")
    if passed:
        table({k: events[k] for k in passed}, "2026-02-01", "2099-12-31", "OUT-OF-SAMPLE 2026-02-01 .. end (IS passers only)")
    say("")
    say("For transparency only (NOT a verdict, not used for selection): OOS for every feature")
    table(events, "2026-02-01", "2099-12-31", "OUT-OF-SAMPLE, all features")
    (HISTORY_DIR / "reports" / "feature_study_f2.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
