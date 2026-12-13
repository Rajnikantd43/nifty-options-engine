"""Round 2 of docs/STRATEGY_LAB.md: price screened trades with REAL option prints.

Entry and exit times come from the index screen (research/screen.py), unchanged.
Each trade is priced two ways on the actual expired contracts:

    V-BUY     buy the ATM option
    V-SPREAD  buy ATM, sell the option 150 points further OTM, same expiry

Every leg pays the modelled half-spread on both sides and statutory charges.
A leg with no traded print earlier that session is unpriced and the trade is
skipped and counted — never estimated.

    python -m research.screen --option-window      (writes the round-2 inputs)
    python -m research.option_sim S1 S3 S4 S5
    python -m research.option_sim --oos=S3:BUY     (only after a recorded IS PASS)
"""

import csv
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402
from research.evaluate import bootstrap  # noqa: E402
from research.manifest import (  # noqa: E402
    QUOTE_MAX_AGE_MINUTES, fingerprint, oos_allowed, record_assessment, write_manifest,
)

IS_START, IS_END = "2024-10-01", "2026-01-31"
OOS_END = "2026-10-06"
STAGE = "option_round2"
RULE = "IS n>=60, mean net/unit>0, iid bootstrap proxyR CI low>-0.05 (round-2 rule as registered)"
SPREAD_WIDTH = 150
ITM_POINTS = 100
# "proxyR": net rupees / (index stop distance x 0.5 delta x lot). A comparable
# yardstick across vehicles, NOT the position's true initial option risk, and
# not the same unit as backtest "budgetR" (net / Rs 2,000).
DELTA_FOR_R = 0.5
STALE: dict[str, int] = defaultdict(int)
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


@lru_cache(maxsize=None)
def expiries():
    return sorted(json.loads((HISTORY_DIR / "options" / "expiries.json").read_text(encoding="utf-8")))


def expiry_for(day: str):
    floor = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return next((e for e in expiries() if e >= floor), None)


@lru_cache(maxsize=4096)
def series(expiry, kind, strike):
    path = HISTORY_DIR / "options" / expiry / f"{kind}_{strike}.csv"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as handle:
        return [(row["timestamp"], float(row["close"])) for row in csv.DictReader(handle)]


@lru_cache(maxsize=256)
def lot_size(expiry):
    for item in json.loads((HISTORY_DIR / "options" / expiry / "contracts.json").read_text(encoding="utf-8")):
        if item.get("lot_size"):
            return int(float(item["lot_size"]))
    return None


def price_at(expiry, kind, strike, day, clock, max_age=None):
    """Close of the latest bar starting at or before day+clock, same session only.

    A print older than `max_age` minutes (default QUOTE_MAX_AGE_MINUTES) is not
    an executable price and returns None, exactly like a missing print.
    """
    rows = series(expiry, kind, strike)
    if not rows:
        return None
    stamp = f"{day}T{clock}"
    chosen = None
    for ts, close in rows:
        if ts[:10] != day:
            if ts[:10] > day:
                break
            continue
        if ts[:16] <= stamp:
            chosen = (ts, close)
        else:
            break
    if chosen is None:
        return None
    limit = QUOTE_MAX_AGE_MINUTES if max_age is None else max_age
    age = (int(clock[:2]) * 60 + int(clock[3:5])) - (int(chosen[0][11:13]) * 60 + int(chosen[0][14:16]))
    if age > limit:
        STALE["stale print"] += 1
        return None
    return chosen[1]


def half(price):
    return max(0.05, price * 0.0025)


def charges(premium, units, side, settings):
    from app.positions.charges import order_charges
    return order_charges(premium, units, side, settings)


def price_trade(trade, vehicle, settings):
    day, long = trade["day"], trade["direction"] == "LONG"
    expiry = expiry_for(day)
    if expiry is None or not (HISTORY_DIR / "options" / expiry / ".complete").exists():
        return None, "no expiry data"
    lot = lot_size(expiry)
    entry = float(trade["entry"])
    atm = int(round(entry / 50.0) * 50)
    kind = "CE" if long else "PE"
    # Round 6 V-ITM: 100 points in the money (lower call strike, higher put strike).
    strike = (atm - ITM_POINTS if long else atm + ITM_POINTS) if vehicle == "ITM" else atm
    legs = [(kind, strike, +1)]
    if vehicle == "SPREAD":
        legs.append((kind, atm + SPREAD_WIDTH if long else atm - SPREAD_WIDTH, -1))
    pnl = cost = 0.0
    for kind_, strike, sign in legs:
        p_in = price_at(expiry, kind_, strike, day, trade["time"])
        p_out = price_at(expiry, kind_, strike, day, trade["exit_time"])
        if p_in is None or p_out is None:
            return None, "unpriced"
        if sign > 0:     # bought: pay ask, receive bid
            fill_in, fill_out = p_in + half(p_in), max(p_out - half(p_out), 0.05)
            cost += charges(fill_in, lot, "BUY", settings) + charges(fill_out, lot, "SELL", settings)
        else:            # sold: receive bid, pay ask to close
            fill_in, fill_out = max(p_in - half(p_in), 0.05), p_out + half(p_out)
            cost += charges(fill_in, lot, "SELL", settings) + charges(fill_out, lot, "BUY", settings)
        pnl += sign * (fill_out - fill_in) * lot
    net = pnl - cost
    risk_rupees = float(trade["risk"]) * DELTA_FOR_R * lot
    return dict(day=day, net=net, per_unit=net / lot, R=net / risk_rupees, lot=lot), None


def report(name, vehicle, trades, settings, label):
    priced, skipped = [], 0
    for trade in trades:
        result, why = price_trade(trade, vehicle, settings)
        if result is None:
            skipped += 1
        else:
            priced.append(result)
    if not priced:
        say(f"   {name} {vehicle:<6} {label}: nothing priced (skipped {skipped})")
        return None
    r = [p["R"] for p in priced]
    units = [p["per_unit"] for p in priced]
    lo, hi = bootstrap(r)
    wins = sum(p["net"] > 0 for p in priced)
    say(f"   {name} {vehicle:<6} {label}: n={len(r):>3} (skipped {skipped})  win {wins / len(r) * 100:5.1f}%  "
        f"net/unit {statistics.fmean(units):+6.2f}  total Rs {sum(p['net'] for p in priced):>+9,.0f}  "
        f"mean proxyR {statistics.fmean(r):+.3f} [{lo:+.3f},{hi:+.3f}]")
    return len(r), statistics.fmean(units), lo


def main(argv) -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    settings = load_settings()
    oos = [a.split("=", 1)[1] for a in argv if a.startswith("--oos=")]   # e.g. --oos=S3:BUY
    names = [a for a in argv if not a.startswith("--")] or ["S1", "S3", "S4", "S5"]
    constants = {"spread_width": SPREAD_WIDTH, "proxyR_delta": DELTA_FOR_R,
                 "half_spread": "max(0.05, 0.25% of price)", "inputs": "screen --option-window"}
    keys = [f"{n}:{v}" for n in {*names, *(i.split(':')[0] for i in oos)} for v in ("BUY", "SPREAD")]
    prints = {key: fingerprint(STAGE, key, settings, [IS_START, IS_END], RULE, constants)
              for key in keys}
    run_id = write_manifest(f"{STAGE}{'_oos' if oos else ''}", settings,
                            {"is": [IS_START, IS_END], **constants}, prints)
    if oos:
        from research.screen import STRATEGIES, build_days
        days = [d for d in build_days() if IS_END < d.date <= OOS_END]
        for item in oos:
            name, vehicle = item.split(":")
            if not oos_allowed(STAGE, item, prints[item]):
                say(f"Refused: {item} has no IS PASS recorded for this exact fingerprint.")
                continue
            trades = [{k: str(v) for k, v in t.items()}
                      for t in (STRATEGIES[name](d) for d in days) if t]
            report(name, vehicle, trades, settings, "OOS")
        return 0
    say("ROUND 2 - screened trades priced on REAL expired NIFTY options (1 lot, charges + modelled spread)")
    say(f"IS {IS_START} .. {IS_END}. Prints older than {QUOTE_MAX_AGE_MINUTES} min are not fills.")
    say("proxyR = net Rs / (index risk points x 0.5 x lot). Selection: n>=60, mean>0, CI low > -0.05.")
    results = {}
    for name in names:
        with open(HISTORY_DIR / "screens" / f"{name}_optwindow.csv", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        ins = [r for r in rows if IS_START <= r["day"] <= IS_END]
        say(f"{name}:")
        for vehicle in ("BUY", "SPREAD"):
            result = report(name, vehicle, ins, settings, "IS ")
            results[f"{name}:{vehicle}"] = (result is not None and result[0] >= 60
                                            and result[1] > 0 and result[2] > -0.05)
    record_assessment(STAGE, results, prints, run_id, {"stale_prints_rejected": dict(STALE)})
    say(f"Passed IS: {[k for k, ok in results.items() if ok] or 'none'}   rejected: {dict(STALE)}")
    (HISTORY_DIR / "reports" / "round2_is.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
