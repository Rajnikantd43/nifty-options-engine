"""Round 5 of docs/STRATEGY_LAB.md: weekly defined-risk premium selling.

S13 weekly iron condor, S14 weekly put credit spread, both held from the day
after the previous expiry to 15:10 on expiry day (or a 2x-credit stop), priced on
real expired-option candles.

    python -m research.weekly_premium --download   fetch the four legs per expiry
    python -m research.weekly_premium              IS evaluation (gated, fingerprinted)
"""

import argparse
import csv
import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, NIFTY, Pacer, load_index, write_rows  # noqa: E402
from research.evaluate import block_bootstrap  # noqa: E402
from research.manifest import fingerprint, record_assessment, write_manifest  # noqa: E402

STAGE = "weekly_premium_round5"
IS_START, IS_END = "2024-10-01", "2026-01-31"
ENTRY_CLOCK, EXIT_CLOCK = "10:00", "15:10"
WING = 100
STOP_MULTIPLE = 2.0
MAX_AGE = 10
RULE = ("IS n>=60 weeks, mean net/maxloss>0, weekly-block lower 95% bound>0, "
        "coverage>=95% (rules 8, 9, 11)")
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def round50(x):
    return int(math.floor(x / 50 + 0.5) * 50)


def plan():
    """One entry plan per expiry: (expiry, entry day, spot, sigma, strikes)."""
    expiries = json.loads((HISTORY_DIR / "options" / "expiries.json").read_text(encoding="utf-8"))
    nifty, vix = load_index("NIFTY"), load_index("VIX")
    days = sorted(nifty)
    vix_days = sorted(vix)
    plans = []
    for previous, expiry in zip(expiries, expiries[1:]):
        entry_day = next((d for d in days if d > previous), None)
        if entry_day is None or entry_day > expiry:
            continue
        bar = next((b for b in nifty[entry_day] if b[0][11:16] == ENTRY_CLOCK), None)
        prior_vix = [d for d in vix_days if d < entry_day]
        if bar is None or not prior_vix:
            plans.append(dict(expiry=expiry, entry_day=entry_day, skip="no 10:00 bar or VIX"))
            continue
        spot = bar[4]
        days_left = (date.fromisoformat(expiry) - date.fromisoformat(entry_day)).days
        sigma = spot * vix[prior_vix[-1]][-1][4] / 100 * math.sqrt(max(days_left, 1) / 365)
        short_call, short_put = round50(spot + sigma), round50(spot - sigma)
        plans.append(dict(expiry=expiry, entry_day=entry_day, spot=spot, sigma=sigma,
                          legs={"CE_short": short_call, "CE_wing": short_call + WING,
                                "PE_short": short_put, "PE_wing": short_put - WING}))
    return plans


def download(pacer):
    """Fetch only the legs the plan needs and that are not already on disk."""
    fetched = 0
    for p in plan():
        if "legs" not in p:
            continue
        folder = HISTORY_DIR / "options" / p["expiry"]
        contracts = {(c.get("instrument_type"), float(c.get("strike_price", 0))): c
                     for c in json.loads((folder / "contracts.json").read_text(encoding="utf-8"))}
        start = p["entry_day"]
        for name, strike in p["legs"].items():
            kind = name[:2]
            path = folder / f"{kind}_{strike}.csv"
            meta = contracts.get((kind, float(strike)))
            if path.exists() or meta is None:
                continue
            data = pacer.get(f"/expired-instruments/historical-candle/"
                             f"{quote(meta['instrument_key'], safe='')}/5minute/{p['expiry']}/{start}")
            candles = (data.get("data") or {}).get("candles") or []
            rows = sorted((c[0], c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else "")
                          for c in candles)
            write_rows(path, ("timestamp", "open", "high", "low", "close", "volume", "oi"), rows)
            fetched += 1
    print(f"fetched {fetched} new legs in {pacer.calls} calls")


def load_leg(expiry, kind, strike):
    path = HISTORY_DIR / "options" / expiry / f"{kind}_{strike}.csv"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as handle:
        return [(r["timestamp"][:16], float(r["close"])) for r in csv.DictReader(handle)]


def mark(series, stamp):
    """Latest close at or before stamp, same session, at most MAX_AGE minutes old."""
    chosen = None
    for ts, close in series:
        if ts > stamp:
            break
        if ts[:10] == stamp[:10]:
            chosen = (ts, close)
    if chosen is None:
        return None
    age = (int(stamp[11:13]) * 60 + int(stamp[14:16])) - (int(chosen[0][11:13]) * 60 + int(chosen[0][14:16]))
    return chosen[1] if age <= MAX_AGE else None


def lot_of(expiry):
    for item in json.loads((HISTORY_DIR / "options" / expiry / "contracts.json").read_text(encoding="utf-8")):
        if item.get("lot_size"):
            return int(float(item["lot_size"]))
    return None


def simulate(p, structure, half, settings, nifty):
    from app.positions.charges import order_charges
    legs = ({"CE_short": -1, "CE_wing": 1, "PE_short": -1, "PE_wing": 1} if structure == "S13"
            else {"PE_short": -1, "PE_wing": 1})
    series = {}
    for name in legs:
        s = load_leg(p["expiry"], name[:2], p["legs"][name])
        if s is None:
            return None, "leg not downloaded"
        series[name] = s
    entry_stamp = f"{p['entry_day']}T{ENTRY_CLOCK}"
    entry = {n: mark(series[n], entry_stamp) for n in legs}
    if any(v is None for v in entry.values()):
        return None, "no fresh entry print"
    fills = {n: (max(entry[n] - half(entry[n]), 0.05) if sign < 0 else entry[n] + half(entry[n]))
             for n, sign in legs.items()}
    credit = sum(-sign * fills[n] for n, sign in legs.items())
    width = WING if structure == "S14" else WING   # each side has the same width
    if not 0 < credit < width:
        return None, "credit outside (0, wing width)"
    credit_mid = sum(-sign * entry[n] for n, sign in legs.items())
    stamps = [b[0][:16] for d in sorted(nifty) if p["entry_day"] <= d <= p["expiry"]
              for b in nifty[d] if b[0][:16] > entry_stamp
              and (d < p["expiry"] or b[0][11:16] <= EXIT_CLOCK)]
    checks = missing = 0
    exit_stamp, reason = None, "EXPIRY_DAY_15:10"
    for stamp in stamps:
        checks += 1
        marks = {n: mark(series[n], stamp) for n in legs}
        if any(v is None for v in marks.values()):
            missing += 1
            continue
        close_mid = sum(-sign * marks[n] for n, sign in legs.items())
        if close_mid - credit >= STOP_MULTIPLE * credit:
            exit_stamp, reason = stamp, "STOP"
            break
    if exit_stamp is None:
        exit_stamp = f"{p['expiry']}T{EXIT_CLOCK}"
    out = {n: mark(series[n], exit_stamp) for n in legs}
    if any(v is None for v in out.values()):
        return None, "no fresh exit print"
    lot = lot_of(p["expiry"])
    pnl = cost = 0.0
    for n, sign in legs.items():
        if sign < 0:
            fill_out = out[n] + half(out[n])
            pnl += (fills[n] - fill_out) * lot
            cost += order_charges(fills[n], lot, "SELL", settings) + order_charges(fill_out, lot, "BUY", settings)
        else:
            fill_out = max(out[n] - half(out[n]), 0.05)
            pnl += (fill_out - fills[n]) * lot
            cost += order_charges(fills[n], lot, "BUY", settings) + order_charges(fill_out, lot, "SELL", settings)
    net = pnl - cost
    max_loss = (WING - credit) * lot
    return dict(day=p["entry_day"], expiry=p["expiry"], net=net, max_loss=max_loss,
                ratio=net / max_loss, credit=credit, credit_mid=credit_mid, reason=reason,
                complete=missing == 0, missing=missing, checks=checks, lot=lot), None


def evaluate():
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    settings = load_settings()
    nifty = load_index("NIFTY")
    plans = [p for p in plan() if IS_START <= p["entry_day"] <= IS_END]
    base = lambda x: max(0.10, x * 0.005)            # noqa: E731
    stress = lambda x: max(0.50, x * 0.02)           # noqa: E731
    constants = {"wing": WING, "stop_multiple": STOP_MULTIPLE, "entry": ENTRY_CLOCK,
                 "exit": EXIT_CLOCK, "half_spread": "max(0.10, 0.5%)", "stress": "max(0.50, 2%)"}
    prints = {s: fingerprint(STAGE, s, settings, [IS_START, IS_END], RULE, constants)
              for s in ("S13", "S14")}
    run_id = write_manifest(STAGE, settings, constants, prints)
    say("ROUND 5 - weekly defined-risk premium selling on REAL expired NIFTY options")
    say(f"IS {IS_START} .. {IS_END} (exposed from 2025; candidate-only verdicts). {RULE}.")
    say("=" * 100)
    verdicts = {}
    for structure in ("S13", "S14"):
        for label, half in (("base", base), ("stress", stress)):
            rows, skipped = [], defaultdict(int)
            for p in plans:
                if "legs" not in p:
                    skipped[p["skip"]] += 1
                    continue
                row, why = simulate(p, structure, half, settings, nifty)
                if row is None:
                    skipped[why] += 1
                else:
                    rows.append(row)
            if not rows:
                say(f"{structure} {label}: nothing priced; skipped {dict(skipped)}")
                verdicts.setdefault(structure, False)
                continue
            complete = [r for r in rows if r["complete"]]
            coverage = len(complete) / len(rows)
            mean, lo, hi, weeks, n, status = block_bootstrap(rows, value="ratio")
            nets = [r["net"] for r in rows]
            stops = sum(r["reason"] == "STOP" for r in rows)
            say(f"{structure} {label:<6}: n={n} weeks={weeks} win {sum(x > 0 for x in nets) / n * 100:5.1f}%  "
                f"avg credit {statistics.fmean(r['credit'] for r in rows):5.1f}  "
                f"avg net Rs {statistics.fmean(nets):+7,.0f}  total Rs {sum(nets):+9,.0f}  "
                f"worst Rs {min(nets):+8,.0f}  stops {stops}")
            say(f"           net/maxloss {mean:+.3f} [{lo:+.3f},{hi:+.3f}] ({status})  "
                f"coverage {coverage * 100:.1f}%  avg max loss Rs {statistics.fmean(r['max_loss'] for r in rows):,.0f}"
                f"  skipped {dict(skipped)}")
            if label == "base":
                verdicts[structure] = (n >= 60 and mean > 0 and status == "OK" and lo > 0
                                       and coverage >= 0.95)
                say(f"           verdict: {'PASS (candidate only)' if verdicts[structure] else 'fail'}")
    record_assessment(STAGE, verdicts, prints, run_id)
    (HISTORY_DIR / "reports" / "round5_weekly_premium.txt").write_text("\n".join(OUT), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.download:
        from app.broker.upstox import UpstoxClient
        from app.config.settings import load_settings
        download(Pacer(UpstoxClient(load_settings())))
        return 0
    evaluate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
