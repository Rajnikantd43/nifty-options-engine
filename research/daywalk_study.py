"""Test the pre-registered day-walk hypotheses DW1-DW8 (docs/STRATEGY_LAB.md, 2026-10-12).

    python -m research.daywalk_study

POST-HOC SOURCE: the ideas came from walking 8/9/12 Oct candle by candle; those
days are excluded. Every rule, threshold, window and hurdle is copied verbatim from
the pre-registration; nothing here may be tuned after seeing results.
"""

import csv
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402
from research.evaluate import block_bootstrap  # noqa: E402
from research.feature_study_f2 import load_series  # noqa: E402
from research.manifest import fingerprint, write_manifest  # noqa: E402

STAGE = "daywalk_dw1_dw8_v1"
IS_START, IS_END = "2024-10-03", "2026-01-31"
OOS_START, OOS_END = "2026-02-01", "2026-10-07"
STRIKE_BAND = 500
MIN_STRIKES = 10
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def eod_hurdle(entry_clock):
    h, m = map(int, entry_clock.split(":"))
    hours = (15 * 60 + 10 - (h * 60 + m)) / 60
    return 4 + 5 * hours


# ------------------------------------------------------------- options OI
def load_option_oi():
    """expiry -> {("CE"|"PE", strike): {timestamp: oi}}"""
    root = HISTORY_DIR / "options"
    data = {}
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        legs = {}
        for path in folder.glob("*_*.csv"):
            kind, strike = path.stem.split("_")
            series = {}
            with open(path, encoding="utf-8") as handle:
                for r in csv.DictReader(handle):
                    try:
                        series[r["timestamp"]] = float(r["oi"])
                    except (KeyError, ValueError):
                        continue
            legs[(kind, float(strike))] = series
        data[folder.name] = legs
    return data


def expiry_for(day, expiries):
    later = [e for e in expiries if e > day]
    return later[0] if later else None


def stamp(day, clock):
    return f"{day}T{clock}:00+05:30"


def oi_sum(legs, kind, center, t):
    total, n = 0.0, 0
    for (k, strike), series in legs.items():
        if k == kind and abs(strike - center) <= STRIKE_BAND and t in series:
            total += series[t]
            n += 1
    return total, n


def max_oi_strike(legs, kind, t):
    best, best_oi = None, -1.0
    for (k, strike), series in legs.items():
        if k == kind and series.get(t, 0) > best_oi:
            best, best_oi = strike, series.get(t, 0)
    return best if best_oi > 0 else None


# ------------------------------------------------------------- helpers
def index_bar(bars, clock):
    for b in bars:
        if b[0][11:16] == clock:
            return b
    return None


def record(events, name, day, direction, entry, exit_60, exit_eod, hurdle_eod, extra=None):
    row = dict(day=day, dir=direction, m60=None, eod=None, hurdle_eod=hurdle_eod)
    if exit_60 is not None:
        row["m60"] = direction * (exit_60 - entry)
    if exit_eod is not None:
        row["eod"] = direction * (exit_eod - entry)
    if extra:
        row.update(extra)
    events[name].append(row)


def build():
    nifty, vix = load_index("NIFTY"), load_index("VIX")
    options = load_option_oi()
    expiries = sorted(options)
    futures = load_series()
    days = sorted(d for d in nifty if IS_START <= d <= OOS_END and len(nifty[d]) >= 70)
    events = defaultdict(list)
    prev_close = {}
    ordered = sorted(nifty)
    for i, d in enumerate(ordered):
        if i:
            prev_close[d] = nifty[ordered[i - 1]][-1][4]
    for d in days:
        bars = nifty[d]
        b0915, b0940 = index_bar(bars, "09:15"), index_bar(bars, "09:40")
        b1040, b1505 = index_bar(bars, "10:40"), index_bar(bars, "15:05")
        exp = expiry_for(d, expiries)
        # ---------------- DW1 / DW2 / DW3: writer flow by 09:40
        if b0915 and b0940 and exp:
            legs = options[exp]
            t0, t1 = stamp(d, "09:15"), stamp(d, "09:40")
            c0, nc0 = oi_sum(legs, "CE", b0915[1], t0)
            c1, nc1 = oi_sum(legs, "CE", b0915[1], t1)
            p0, np0 = oi_sum(legs, "PE", b0915[1], t0)
            p1, np1 = oi_sum(legs, "PE", b0915[1], t1)
            if min(nc0, nc1, np0, np1) >= MIN_STRIKES:
                dc, dp = c1 - c0, p1 - p0
                denom = abs(dc) + abs(dp)
                ratio = (dp - dc) / denom if denom else 0.0
                direction = 1 if ratio >= 0.33 else -1 if ratio <= -0.33 else 0
                if direction:
                    entry = b0940[4]
                    hurdle = eod_hurdle("09:45")
                    record(events, "DW1_writer_flow", d, direction, entry,
                           b1040[4] if b1040 else None, b1505[4] if b1505 else None, hurdle)
                    v = vix.get(d, [])
                    v0, v1 = index_bar(v, "09:15"), index_bar(v, "09:40")
                    if v0 and v1 and (v1[4] - v0[1]) * direction < 0:
                        record(events, "DW2_flow_plus_vix", d, direction, entry,
                               b1040[4] if b1040 else None, b1505[4] if b1505 else None, hurdle)
                    pc = prev_close.get(d)
                    if pc and abs(b0915[1] - pc) >= 0.003 * pc and (b0915[1] - pc) * direction < 0:
                        record(events, "DW3_flow_fades_gap", d, direction, entry,
                               b1040[4] if b1040 else None, b1505[4] if b1505 else None, hurdle)
        # ---------------- DW6: max put-OI strike migration
        if exp and b0915:
            legs = options[exp]
            base = max_oi_strike(legs, "PE", stamp(d, "09:30"))
            if base is not None:
                for b in bars:
                    clock = b[0][11:16]
                    if not "09:45" <= clock <= "14:10":
                        continue
                    now = max_oi_strike(legs, "PE", b[0])
                    if now is not None and abs(now - base) >= 100:
                        direction = 1 if now > base else -1
                        later = index_bar(bars, (datetime.fromisoformat(b[0]) + timedelta(minutes=60)).strftime("%H:%M"))
                        record(events, "DW6_put_oi_migration", d, direction, b[4],
                               later[4] if later else None, None, None)
                        break
        # ---------------- DW8: fade a strong trend at 14:00
        b1355, b1455 = index_bar(bars, "13:55"), index_bar(bars, "14:55")
        if b0915 and b1355:
            trend = b1355[4] - b0915[1]
            if abs(trend) >= 0.008 * b0915[1]:
                record(events, "DW8_fade_trend_1400", d, -1 if trend > 0 else 1, b1355[4],
                       b1455[4] if b1455 else None, None, None)

    # ---------------- futures-based DW4 / DW5 / DW7
    atr, prev_c, prev_contract = None, None, None
    for d in sorted(futures):
        bars = futures[d]
        atrs = []
        for b in bars:
            tr = b["h"] - b["l"] if prev_c is None or b["contract"] != prev_contract else \
                max(b["h"] - b["l"], abs(b["h"] - prev_c), abs(b["l"] - prev_c))
            atr = tr if atr is None else (atr * 13 + tr) / 14
            atrs.append(atr)
            prev_c, prev_contract = b["c"], b["contract"]
        day = d.isoformat()
        if not IS_START <= day <= OOS_END:
            continue
        by_clock = {b["t"].strftime("%H:%M"): k for k, b in enumerate(bars)}
        if "09:15" not in by_clock:
            continue
        first = bars[by_clock["09:15"]]
        cum_pv = cum_v = 0.0
        vwaps = []
        for b in bars:
            typical = (b["h"] + b["l"] + b["c"]) / 3
            cum_pv += typical * b["v"]
            cum_v += b["v"]
            vwaps.append(cum_pv / cum_v if cum_v else b["c"])

        def close_at(clock):
            k = by_clock.get(clock)
            return bars[k]["c"] if k is not None else None
        # DW4
        k1010 = by_clock.get("10:10")
        if k1010 is not None and first["oi"] > 0:
            b = bars[k1010]
            dpx = (b["c"] - first["o"]) / first["o"] * 100
            doi = (b["oi"] / first["oi"] - 1) * 100
            direction = -1 if (dpx <= -0.15 and doi >= 0.3) else 1 if (dpx >= 0.15 and doi <= -0.3) else 0
            if direction:
                record(events, "DW4_fut_oi_regime", day, direction, b["c"], close_at("11:10"),
                       close_at("15:05"), eod_hurdle("10:15"))
        # DW5
        k1025 = by_clock.get("10:25")
        window = [by_clock.get(c) for c in ("09:30", "09:35", "09:40", "09:45", "09:50", "09:55",
                                            "10:00", "10:05", "10:10", "10:15", "10:20", "10:25")]
        if k1025 is not None and None not in window:
            above = all(bars[k]["c"] > vwaps[k] for k in window)
            below = all(bars[k]["c"] < vwaps[k] for k in window)
            if above or below:
                record(events, "DW5_vwap_side", day, 1 if above else -1, bars[k1025]["c"], close_at("11:25"),
                       close_at("15:05"), eod_hurdle("10:30"))
        # DW7
        for k, b in enumerate(bars):
            clock = b["t"].strftime("%H:%M")
            if not "09:45" <= clock <= "14:10" or k == 0 or bars[k - 1]["oi"] <= 0:
                continue
            doi = (b["oi"] / bars[k - 1]["oi"] - 1) * 100
            if doi > -0.15:
                continue
            day_low = min(x["l"] for x in bars[:k + 1])
            day_high = max(x["h"] for x in bars[:k + 1])
            direction = 0
            if b["l"] <= day_low + 0.3 * atrs[k] and b["c"] < vwaps[k]:
                direction = 1
            elif b["h"] >= day_high - 0.3 * atrs[k] and b["c"] > vwaps[k]:
                direction = -1
            if direction:
                t = b["t"]
                c30 = close_at((t + timedelta(minutes=30)).strftime("%H:%M"))
                c60 = close_at((t + timedelta(minutes=60)).strftime("%H:%M"))
                record(events, "DW7_oi_drop_at_extreme", day, direction, b["c"], c60, None, None,
                       {"m30": direction * (c30 - b["c"]) if c30 is not None else None})
    return events


PRIMARY = {"DW1_writer_flow": "eod", "DW2_flow_plus_vix": "eod", "DW3_flow_fades_gap": "eod",
           "DW4_fut_oi_regime": "eod", "DW5_vwap_side": "eod", "DW6_put_oi_migration": "m60",
           "DW7_oi_drop_at_extreme": "m60", "DW8_fade_trend_1400": "m60"}


def evaluate(events, start, end, names, title):
    say(title)
    say(f"{'hypothesis':<24}{'horizon':>8}{'n':>6}{'weeks':>7}{'hit':>7}{'mean':>9}{'95% CI':>20}{'hurdle':>8}"
        f"{'mean 60m':>10}  verdict")
    passed = []
    for name in names:
        horizon = PRIMARY[name]
        rows = [r for r in events.get(name, []) if start <= r["day"] <= end and r[horizon] is not None]
        if len(rows) < 5:
            say(f"{name:<24}{horizon:>8}{len(rows):>6}  too few events")
            continue
        hurdle = statistics.fmean(r["hurdle_eod"] for r in rows) if horizon == "eod" else 9.0
        mean, lo, hi, weeks, n, status = block_bootstrap(rows, value=horizon)
        hit = sum(r[horizon] > 0 for r in rows) / n * 100
        m60 = [r["m60"] for r in rows if r.get("m60") is not None]
        ok = status == "OK" and mean > hurdle and lo > hurdle
        verdict = "PASS" if ok else ("positive, below hurdle" if mean > 0 else "no edge")
        if ok:
            passed.append(name)
        say(f"{name:<24}{horizon:>8}{n:>6}{weeks:>7}{hit:>6.1f}%{mean:>+9.2f}   [{lo:+7.2f},{hi:+7.2f}]{hurdle:>8.1f}"
            f"{(statistics.fmean(m60) if m60 else float('nan')):>+10.2f}  {verdict}")
    return passed


def build_addendum():
    """DW1b/DW2b (addendum, pre-registered after DW1-DW8): OI change vs the PREVIOUS
    session's last bar, same expiry, to the 09:40 bar close."""
    nifty, vix = load_index("NIFTY"), load_index("VIX")
    options = load_option_oi()
    expiries = sorted(options)
    ordered = sorted(nifty)
    events = defaultdict(list)
    for i, d in enumerate(ordered):
        if i == 0 or not IS_START <= d <= OOS_END or len(nifty[d]) < 70:
            continue
        prev = ordered[i - 1]
        exp = expiry_for(d, expiries)
        if exp is None or expiry_for(prev, expiries) != exp:
            continue
        bars = nifty[d]
        b0915, b0940 = index_bar(bars, "09:15"), index_bar(bars, "09:40")
        b1040, b1505 = index_bar(bars, "10:40"), index_bar(bars, "15:05")
        if not (b0915 and b0940):
            continue
        legs = options[exp]
        t_prev, t_now = stamp(prev, "15:25"), stamp(d, "09:40")
        c0, nc0 = oi_sum(legs, "CE", b0915[1], t_prev)
        c1, nc1 = oi_sum(legs, "CE", b0915[1], t_now)
        p0, np0 = oi_sum(legs, "PE", b0915[1], t_prev)
        p1, np1 = oi_sum(legs, "PE", b0915[1], t_now)
        if min(nc0, nc1, np0, np1) < MIN_STRIKES:
            continue
        dc, dp = c1 - c0, p1 - p0
        denom = abs(dc) + abs(dp)
        ratio = (dp - dc) / denom if denom else 0.0
        direction = 1 if ratio >= 0.33 else -1 if ratio <= -0.33 else 0
        if not direction:
            continue
        entry, hurdle = b0940[4], eod_hurdle("09:45")
        record(events, "DW1b_flow_vs_prev_close", d, direction, entry,
               b1040[4] if b1040 else None, b1505[4] if b1505 else None, hurdle)
        vprev, vnow = vix.get(prev, []), index_bar(vix.get(d, []), "09:40")
        if vprev and vnow and (vnow[4] - vprev[-1][4]) * direction < 0:
            record(events, "DW2b_flow_prev_plus_vix", d, direction, entry,
                   b1040[4] if b1040 else None, b1505[4] if b1505 else None, hurdle)
    return events


def main_addendum() -> int:
    PRIMARY.update({"DW1b_flow_vs_prev_close": "eod", "DW2b_flow_prev_plus_vix": "eod"})
    names = ["DW1b_flow_vs_prev_close", "DW2b_flow_prev_plus_vix"]
    constants = {"strike_band": STRIKE_BAND, "min_strikes": MIN_STRIKES, "is": [IS_START, IS_END],
                 "oos": [OOS_START, OOS_END], "addendum": "DW1b/DW2b"}
    run_id = write_manifest(STAGE + "_addendum", extra=constants, fingerprints={"DWb": fingerprint(
        STAGE + "_addendum", "DW1b-DW2b", window=[IS_START, OOS_END],
        rule="IS mean > hurdle and CI low > hurdle; OOS for passers", extra=constants)})
    events = build_addendum()
    say(f"DAY-WALK ADDENDUM DW1b/DW2b (tests #9-#10 of the family; run {run_id[-12:]})")
    say("=" * 118)
    passed = evaluate(events, IS_START, IS_END, names, f"IN-SAMPLE {IS_START} .. {IS_END}")
    say(f"IS passers judged out-of-sample: {passed or 'none'}")
    if passed:
        evaluate(events, OOS_START, OOS_END, passed, f"OUT-OF-SAMPLE {OOS_START} .. {OOS_END} (IS passers only)")
    say("Transparency only (NOT a verdict):")
    evaluate(events, OOS_START, OOS_END, names, f"OUT-OF-SAMPLE {OOS_START} .. {OOS_END}, all")
    (HISTORY_DIR / "reports" / "daywalk_dw1b_dw2b.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


def main() -> int:
    if "--addendum" in sys.argv:
        return main_addendum()
    constants = {"strike_band": STRIKE_BAND, "min_strikes": MIN_STRIKES, "primary": PRIMARY,
                 "is": [IS_START, IS_END], "oos": [OOS_START, OOS_END]}
    run_id = write_manifest(STAGE, extra=constants, fingerprints={"DW": fingerprint(
        STAGE, "DW1-DW8", window=[IS_START, OOS_END], rule="IS mean > hurdle and CI low > hurdle; OOS for passers",
        extra=constants)})
    events = build()
    say(f"DAY-WALK HYPOTHESES DW1-DW8 (post-hoc source, pre-registered 2026-10-12; run {run_id[-12:]})")
    say("Signed move = in the hypothesis direction, in NIFTY points. EOD hurdle = 4 + 5 x hours held; 60m hurdle = 9.")
    say("=" * 118)
    passed = evaluate(events, IS_START, IS_END, list(PRIMARY), f"IN-SAMPLE {IS_START} .. {IS_END}")
    say("=" * 118)
    say(f"IS passers judged out-of-sample: {passed or 'none'}")
    if passed:
        evaluate(events, OOS_START, OOS_END, passed, f"OUT-OF-SAMPLE {OOS_START} .. {OOS_END} (IS passers only)")
    say("")
    say("Transparency only (NOT a verdict, not used for selection): OOS for every hypothesis")
    evaluate(events, OOS_START, OOS_END, list(PRIMARY), f"OUT-OF-SAMPLE {OOS_START} .. {OOS_END}, all")
    dw7 = [r for r in events.get("DW7_oi_drop_at_extreme", []) if IS_START <= r["day"] <= IS_END and r.get("m30") is not None]
    if dw7:
        say(f"DW7 30-minute (reported, not primary): n={len(dw7)} mean {statistics.fmean(r['m30'] for r in dw7):+.2f}")
    (HISTORY_DIR / "reports" / "daywalk_dw1_dw8.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
