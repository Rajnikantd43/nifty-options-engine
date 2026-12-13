"""Round 3 of docs/STRATEGY_LAB.md: defined-risk premium selling on real prices.

S9 / S10: an intraday iron condor (short ATM±100, long ATM±250) on the nearest
expiry at least one day away, exited at 15:10 or when the loss reaches 1.5x the
credit. Prices are the real 5-minute closes of the expired contracts; every leg
pays the modelled half-spread both ways and statutory charges.

    python -m research.condor_sim [--oos]
"""

import statistics
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, load_index  # noqa: E402
from research.evaluate import bootstrap  # noqa: E402
from research.manifest import (  # noqa: E402
    QUOTE_MAX_AGE_MINUTES, fingerprint, oos_allowed, record_assessment, write_manifest,
)

RULE = ("IS n>=100, mean net/maxloss>0, iid bootstrap CI low>-0.02, "
        "stop-path coverage>=95% (round-3 rule + registered missing-mark policy)")
MIN_PATH_COVERAGE = 0.95
from research.option_sim import (  # noqa: E402
    IS_END, IS_START, OOS_END, STALE, charges, expiry_for, half, lot_size, price_at,
)

STAGE = "condor_round3"

SHORT, WING = 100, 250
STOP_MULTIPLE = 1.5
EXIT_CLOCK = "15:10"
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def condor_day(day, bars, entry_clock, settings, gap):
    expiry = expiry_for(day)
    if expiry is None or not (HISTORY_DIR / "options" / expiry / ".complete").exists():
        return None, "no expiry data"
    entry_bar = next((b for b in bars if b[0][11:16] == entry_clock), None)
    if entry_bar is None:
        return None, "no entry bar"
    atm = int(round(entry_bar[4] / 50.0) * 50)
    legs = [("CE", atm + SHORT, -1), ("PE", atm - SHORT, -1),
            ("CE", atm + WING, +1), ("PE", atm - WING, +1)]
    lot = lot_size(expiry)
    entry = {}
    for kind, strike, sign in legs:
        p = price_at(expiry, kind, strike, day, entry_clock)
        if p is None:
            return None, "unpriced"
        entry[(kind, strike)] = p
    # Fills: sold legs at bid, bought legs at ask. Baseline = credit RECEIVED
    # (executable), per the spec; frozen after the Codex review.
    fills_in = {(k, s): (max(entry[(k, s)] - half(entry[(k, s)]), 0.05) if sign < 0
                         else entry[(k, s)] + half(entry[(k, s)])) for k, s, sign in legs}
    credit = sum(-sign * fills_in[(k, s)] for k, s, sign in legs)
    if not 0 < credit < WING - SHORT:
        return None, "credit outside (0, wing width)"
    exit_clock, reason = EXIT_CLOCK, "TIME"
    checks = missing = 0
    for bar in bars:
        clock = bar[0][11:16]
        if clock <= entry_clock or clock > EXIT_CLOCK:
            continue
        checks += 1
        marks = {(k, s): price_at(expiry, k, s, day, clock) for k, s, _ in legs}
        if any(v is None for v in marks.values()):
            # Missing-mark policy (registered): the stop could not be observed
            # on this bar. The position is kept but flagged as an incomplete
            # path and reported separately; it is never treated as fully observed.
            missing += 1
            continue
        close_cost_mid = sum(-sign * marks[(k, s)] for k, s, sign in legs)
        loss = close_cost_mid - credit
        if loss >= STOP_MULTIPLE * credit:
            exit_clock, reason = clock, "STOP"
            break
    pnl = cost = 0.0
    for kind, strike, sign in legs:
        p_out = price_at(expiry, kind, strike, day, exit_clock)
        if p_out is None:
            return None, "unpriced exit"
        p_in = fills_in[(kind, strike)]
        if sign < 0:
            fill_out = p_out + half(p_out)
            cost += charges(p_in, lot, "SELL", settings) + charges(fill_out, lot, "BUY", settings)
            pnl += (p_in - fill_out) * lot
        else:
            fill_out = max(p_out - half(p_out), 0.05)
            cost += charges(p_in, lot, "BUY", settings) + charges(fill_out, lot, "SELL", settings)
            pnl += (fill_out - p_in) * lot
    net = pnl - cost
    max_loss = (WING - SHORT - credit) * lot
    if max_loss <= 0:
        return None, "non-positive max loss"
    dte = (date.fromisoformat(expiry) - date.fromisoformat(day)).days
    return dict(day=day, net=net, max_loss=max_loss, ratio=net / max_loss, reason=reason,
                credit=credit, dte=dte, gap=gap, checks=checks, missing_marks=missing,
                complete=missing == 0), None


def summarise(name, label, rows):
    if not rows:
        say(f"   {name} {label}: no trades")
        return None
    ratio = [r["ratio"] for r in rows]
    lo, hi = bootstrap(ratio)
    nets = [r["net"] for r in rows]
    stops = sum(r["reason"] == "STOP" for r in rows)
    say(f"   {name} {label}: n={len(rows):>3}  win {sum(n > 0 for n in nets) / len(nets) * 100:5.1f}%  "
        f"avg credit {statistics.fmean(r['credit'] for r in rows):5.1f}  avg net Rs {statistics.fmean(nets):>+7,.0f}  "
        f"total Rs {sum(nets):>+9,.0f}  worst Rs {min(nets):>+8,.0f}  stops {stops}  "
        f"net/maxloss {statistics.fmean(ratio):+.3f} [{lo:+.3f},{hi:+.3f}]")
    return len(rows), statistics.fmean(ratio), lo


def main(argv) -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    settings = load_settings()
    oos = "--oos" in argv
    nifty = load_index("NIFTY")
    days = sorted(nifty)
    constants = {"short": SHORT, "wing": WING, "stop_multiple": STOP_MULTIPLE,
                 "stop_baseline": "executable credit received; loss marked at mid",
                 "missing_mark_policy": "flag + report separately; verdict needs >=95% coverage"}
    prints = {name: fingerprint(STAGE, name, settings, [IS_START, IS_END], RULE,
                                {**constants, "entry": clock})
              for name, clock in (("S9", "09:45"), ("S10", "13:00"))}
    run_id = write_manifest(f"{STAGE}{'_oos' if oos else ''}", settings, constants, prints)
    say("ROUND 3 - intraday iron condor on REAL expired NIFTY options (1 lot per leg)")
    say(f"short ATM+/-{SHORT}, wings ATM+/-{WING}; stop at loss >= {STOP_MULTIPLE}x credit "
        f"received; exit {EXIT_CLOCK}; prints older than {QUOTE_MAX_AGE_MINUTES} min rejected")
    verdicts = {}
    for name, clock in (("S9", "09:45"), ("S10", "13:00")):
        if oos and not oos_allowed(STAGE, name, prints[name]):
            say(f"   {name} OOS: refused (no IS PASS recorded for this exact fingerprint)")
            continue
        results = []
        skipped = defaultdict(int)
        first, last = (IS_END, OOS_END) if oos else (IS_START, IS_END)
        for i, day in enumerate(days):
            # Only the requested window is ever simulated.
            if i == 0 or not (first < day <= last if oos else first <= day <= last):
                continue
            gap = nifty[day][0][1] / nifty[days[i - 1]][-1][4] - 1
            row, why = condor_day(day, nifty[day], clock, settings, gap)
            if row is None:
                skipped[why] += 1
            else:
                results.append(row)
        say(f"{name} (entry {clock}) skipped: {dict(skipped)}")
        complete = [r for r in results if r["complete"]]
        coverage = len(complete) / len(results) if results else 0.0
        say(f"   {name} stop-path coverage: {len(complete)}/{len(results)} positions fully observed "
            f"({coverage * 100:.1f}%); missing marks on {sum(r['missing_marks'] for r in results)} "
            f"of {sum(r['checks'] for r in results)} checks")
        if oos:
            summarise(name, "OOS", results)
            continue
        result = summarise(name, "IS ", results)
        summarise(name, "IS complete-path only", complete)
        summarise(name, "IS incomplete-path only", [r for r in results if not r["complete"]])
        for dte in sorted({r["dte"] for r in results}):
            summarise(name, f"IS dte={dte}", [r for r in results if r["dte"] == dte])
        summarise(name, "IS |gap|>=0.6%", [r for r in results if abs(r["gap"]) >= 0.006])
        passed = (result is not None and result[0] >= 100 and result[1] > 0 and result[2] > -0.02
                  and coverage >= MIN_PATH_COVERAGE)
        verdicts[name] = passed
        verdict = ("PASS" if passed else
                   "INCONCLUSIVE (stop-path coverage below 95%)" if coverage < MIN_PATH_COVERAGE
                   else "fail")
        say(f"   {name} IS verdict: {verdict}")
    if not oos:
        record_assessment(STAGE, verdicts, prints, run_id, {"stale_prints_rejected": dict(STALE)})
    (HISTORY_DIR / "reports" / ("round3_oos.txt" if oos else "round3_is.txt")).write_text(
        "\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
