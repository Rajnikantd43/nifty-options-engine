"""Feature study F1 (docs/STRATEGY_LAB.md): do textbook chart patterns predict?

Event study on NIFTY 5-minute index bars using Codex's exact
`app.analysis.chart_context.analyze()` definitions plus RSI/EMA/MACD crosses.
For every closed bar 09:45 .. 14:10 the detector sees only bars that closed at or
before that bar; the outcome is the signed index move over the next 6 and 12
bars of the same session. Fingerprinted, IS only.

    python -m research.feature_study
"""

import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402
from research.data_profile import profile_index  # noqa: E402
from research.evaluate import block_bootstrap  # noqa: E402
from research.manifest import fingerprint, write_manifest  # noqa: E402

STAGE = "feature_study_f1_v2"
IS_START, IS_END = "2022-01-03", "2026-01-31"
COST_POINTS = 9.0          # option-buyer equivalent: 4 friction + 5 per hour
WINDOW = 300
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def events_at(context, previous):
    """(name, direction) events on the bar the context was computed for."""
    found = []
    for name in context["candlesticks"]:
        if name == "BULLISH_ENGULFING":
            found.append(("engulfing", 1))
        elif name == "BEARISH_ENGULFING":
            found.append(("engulfing", -1))
    for sweep in context["liquidity_sweeps"]:
        found.append(("liquidity_sweep", 1 if sweep["side"] == "LOW_REJECTION" else -1))
    for name in context["chart_patterns"]:
        found.append(("range_breakout", 1 if name.endswith("UP") else -1))
    as_of = context["as_of"]
    for gap in context["fvg"]:
        if _formed_on_last_bar(gap["formed_at"], as_of):
            found.append(("fvg_new", 1 if gap["side"] == "DEMAND" else -1))
    for zone in context["supply_demand"]:
        if _formed_on_last_bar(zone["confirmed_at"], as_of):
            found.append(("supply_demand_new", 1 if zone["side"] == "DEMAND" else -1))
    if previous is not None:
        r0, r1 = previous["rsi"], context["rsi"]
        if r0 is not None and r1 is not None:
            if r0 >= 30 > r1:
                found.append(("rsi_extreme", 1))
            if r0 <= 70 < r1:
                found.append(("rsi_extreme", -1))
        e0, e1 = previous["ema"], context["ema"]
        if None not in (e0["9"], e0["21"], e1["9"], e1["21"]):
            if e0["9"] <= e0["21"] and e1["9"] > e1["21"]:
                found.append(("ema_cross", 1))
            if e0["9"] >= e0["21"] and e1["9"] < e1["21"]:
                found.append(("ema_cross", -1))
        h0, h1 = previous["macd"].get("histogram"), context["macd"].get("histogram")
        if h0 is not None and h1 is not None:
            if h0 <= 0 < h1:
                found.append(("macd_cross", 1))
            if h0 >= 0 > h1:
                found.append(("macd_cross", -1))
    fib = context["fibonacci"]
    if fib and previous is not None:
        start, end = fib["start"], fib["end"]
        lo, hi = sorted((fib["retracements"]["0.5"], fib["retracements"]["0.618"]))
        close, before = context["_close"], previous["_close"]
        if lo <= close <= hi and not lo <= before <= hi:
            # v2 (Codex): the band must be the SAME swing on both observations;
            # a newly confirmed anchor moving the band under price is not a pullback.
            old = previous["fibonacci"]
            same = old is not None and (old["start"], old["end"], old["confirmed_at"]) == \
                (fib["start"], fib["end"], fib["confirmed_at"])
            found.append(("fibonacci_pullback" if same else "fib_anchor_change",
                          1 if end > start else -1))
    return found


def _formed_on_last_bar(formed_at, as_of):
    # formed_at is the third bar's start; it is the bar evaluated when its close = as_of
    return datetime.fromisoformat(formed_at) + timedelta(minutes=5) == datetime.fromisoformat(as_of)


def build():
    from app.analysis.chart_context import analyze
    from app.market_data.models import Candle
    from app.utils.time_utils import IST
    nifty, data_quality = profile_index("NIFTY", IS_START, IS_END)
    if data_quality["status"] == "BLOCKED":
        raise RuntimeError(f"F1 blocked by input data quality: {data_quality}")
    days = [d for d in sorted(nifty) if len(nifty[d]) >= 70]
    candles = [Candle("NSE_INDEX|Nifty 50", datetime.fromisoformat(t).astimezone(IST), 5,
                      o, h, l, c, closed=True) for d in days for (t, o, h, l, c) in nifty[d]]
    # Wilder ATR, continuous, value at each bar.
    atr, previous_close, atrs = None, None, []
    for c in candles:
        tr = c.high - c.low if previous_close is None else max(
            c.high - c.low, abs(c.high - previous_close), abs(c.low - previous_close))
        atr = tr if atr is None else (atr * 13 + tr) / 14
        atrs.append(atr)
        previous_close = c.close
    events, baseline = defaultdict(list), []
    incomplete = defaultdict(int)
    by_day = defaultdict(list)
    at = {c.start: i for i, c in enumerate(candles)}
    for i, c in enumerate(candles):
        by_day[c.start.date().isoformat()].append(i)
    for day, indices in by_day.items():
        if not IS_START <= day <= IS_END:
            continue
        previous = None
        for i in indices:
            clock = candles[i].start.strftime("%H:%M")
            if not "09:40" <= clock <= "14:10":
                continue
            now = candles[i].start + timedelta(minutes=5)
            context = analyze(candles[max(0, i - WINDOW + 1):i + 1], now)
            context["_close"] = candles[i].close
            # v2 (Codex): exact clock horizons. The bar exactly 30/60 minutes
            # later must exist; a missing candle is an incomplete path, never a
            # silently stretched horizon.
            j6 = at.get(candles[i].start + timedelta(minutes=30))
            j12 = at.get(candles[i].start + timedelta(minutes=60))
            found = events_at(context, previous) if clock >= "09:45" else []
            if clock >= "09:45":
                if j6 is None or j12 is None:
                    for name, _ in found:
                        incomplete[name] += 1
                    incomplete["_bars"] += 1
                else:
                    move6 = candles[j6].close - candles[i].close
                    move12 = candles[j12].close - candles[i].close
                    baseline.append(abs(move12))
                    for name, direction in found:
                        events[name].append(dict(day=day, pts6=direction * move6, pts12=direction * move12,
                                                 atr12=direction * move12 / atrs[i]))
            previous = context
    return events, baseline, incomplete, data_quality


def main() -> int:
    constants = {"cost_points": COST_POINTS, "window": WINDOW, "clock": ["09:45", "14:10"],
                 "definitions": "app.analysis.chart_context.analyze v1"}
    run_id = write_manifest(STAGE, extra=constants,
                            fingerprints={"F1": fingerprint(STAGE, "F1", window=[IS_START, IS_END],
                                                            rule="mean 60m signed move > 9 pts and block low > 9",
                                                            extra=constants)})
    events, baseline, incomplete, data_quality = build()
    say(f"FEATURE STUDY F1 v2 - textbook patterns on NIFTY 5m, IS {IS_START} .. {IS_END} (run {run_id[-12:]})")
    say("v2 fixes (Codex review): exact 30/60-minute timestamps; Fibonacci anchor frozen "
        "across both observations (anchor changes reported separately).")
    say(f"Incomplete paths excluded: {dict(incomplete)}")
    say("Input profile: "
        f"{data_quality['status']}; {data_quality['session_count']} sessions; "
        f"{data_quality['rows_used']} bars; {data_quality['invalid_rows']} invalid; "
        f"{data_quality['duplicate_timestamps']} duplicate; "
        f"{data_quality['missing_slot_count']} missing regular-session slots; "
        f"bounded rows SHA-256 {data_quality['bounded_rows_sha256']}")
    say(f"Unconditional |60-minute move| median {statistics.median(baseline):.1f} pts, mean "
        f"{statistics.fmean(baseline):.1f} pts (n={len(baseline)}). Cost hurdle {COST_POINTS:.0f} pts.")
    say("Signed move = in the textbook direction. Weekly block bootstrap 95% CI of the mean.")
    say("=" * 108)
    say(f"{'feature':<20}{'n':>6}{'weeks':>7}{'hit60':>8}{'mean 30m':>10}{'mean 60m':>10}"
        f"{'  60m CI (pts)':>22}{'mean ATR':>10}  verdict")
    for name in sorted(events, key=lambda k: -len(events[k])):
        rows = events[name]
        mean, lo, hi, weeks, n, status = block_bootstrap(rows, value="pts12")
        hit = sum(r["pts12"] > 0 for r in rows) / n * 100
        verdict = "WORTH BUILDING ON" if status == "OK" and mean > COST_POINTS and lo > COST_POINTS else \
            ("positive, below cost" if mean > 0 else "no edge")
        say(f"{name:<20}{n:>6}{weeks:>7}{hit:>7.1f}%{statistics.fmean(r['pts6'] for r in rows):>+10.2f}"
            f"{mean:>+10.2f}   [{lo:+7.2f},{hi:+7.2f}]{statistics.fmean(r['atr12'] for r in rows):>+10.3f}  {verdict}")
    (HISTORY_DIR / "reports" / "feature_study_f1.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
