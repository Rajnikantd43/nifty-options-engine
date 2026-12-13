"""Executable option costs measured from the engine's recorded live chains.

For every recorded chain row (each strike, CE and PE, every cycle) it measures
quote validity, the real bid/ask spread versus the spread the historical option
simulator assumes (2 x max(0.05, 0.25% of premium)), and the first-order index
move a long option must make to pay spread + charges + theta over 15/30/60 min.

MEASUREMENT ONLY: no strategy returns or outcomes are computed, so the forward
holdout (2026-10-12 onward) is not used to select or score anything.

    python -m research.decision.quote_study
"""

import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.decision.option_execution import modeled_backtest_spread  # noqa: E402

LOT = 65
HORIZONS = (15, 30, 60)
STEP = 50


def _f(v):
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def _bucket(clock):
    return ("09:15-10:00" if clock < "10:00" else "10:00-12:00" if clock < "12:00"
            else "12:00-14:00" if clock < "14:00" else "14:00-15:30")


def rows(data_dir):
    csv.field_size_limit(10**9)
    for folder in sorted(p for p in Path(data_dir).iterdir() if p.is_dir() and p.name[:2] == "20"):
        path = folder / "option_chain.csv"
        if not path.exists():
            continue
        with open(path, newline="", encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                yield folder.name, r


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


def study(data_dir, settings):
    from app.positions.charges import BUY, SELL, order_charges
    validity = defaultdict(lambda: defaultdict(int))
    spreads = defaultdict(list)          # (step, bucket) -> [(spread, spread_pct, model)]
    hurdles = defaultdict(list)          # (step, horizon) -> points
    days = set()
    for day, r in rows(data_dir):
        days.add(day)
        spot, strike = _f(r["spot"]), _f(r["strike"])
        if spot is None or strike is None:
            continue
        atm = round(spot / STEP) * STEP
        clock = r["timestamp"][11:16]
        for side, sign in (("ce", 1), ("pe", -1)):
            step = int(round((strike - atm) / STEP)) * sign      # negative = in the money
            bid, ask, ltp = _f(r[f"{side}_bid"]), _f(r[f"{side}_ask"]), _f(r[f"{side}_ltp"])
            delta, theta = _f(r[f"{side}_delta"]), _f(r[f"{side}_theta"])
            v = validity[step if abs(step) <= 4 else "far"]
            v["rows"] += 1
            if bid is None or ask is None:
                v["missing_bid_ask"] += 1
                continue
            if bid <= 0 or ask <= 0:
                v["zero_side"] += 1
                continue
            if ask < bid:
                v["crossed"] += 1
                continue
            if delta is None or theta is None:
                v["missing_greeks"] += 1
            v["valid"] += 1
            if abs(step) > 2:
                continue
            mid = (bid + ask) / 2
            spreads[(step, _bucket(clock))].append((ask - bid, (ask - bid) / mid * 100, modeled_backtest_spread(mid)))
            if delta and theta is not None and abs(delta) >= 0.05:
                charges = (order_charges(ask, LOT, BUY, settings) + order_charges(bid, LOT, SELL, settings)) / LOT
                for h in HORIZONS:
                    hurdles[(step, h)].append((ask - bid + charges + abs(theta) * h / 375) / abs(delta))
    return days, validity, spreads, hurdles


def report(days, validity, spreads, hurdles):
    out = {"days": sorted(days), "validity": {str(k): dict(v) for k, v in validity.items()},
           "spread": {}, "hurdle_points": {}}
    lines = [f"EXECUTABLE OPTION COSTS from recorded live chains: {len(days)} sessions "
             f"({min(days)} .. {max(days)}), lot {LOT}. Measurement only; no returns.",
             "", "Quote validity by moneyness step (negative = ITM):"]
    for k in sorted(validity, key=lambda x: (isinstance(x, str), x)):
        v = validity[k]
        lines.append(f"  step {str(k):>4}: rows {v['rows']:>6}  valid {v['valid'] / max(v['rows'], 1):6.1%}  "
                     f"missing bid/ask {v['missing_bid_ask']}  zero side {v['zero_side']}  crossed {v['crossed']}  "
                     f"missing greeks {v['missing_greeks']}")
    lines += ["", "Real full spread vs the backtest model (2 x max(0.05, 0.25% x premium)), steps -2..+2:"]
    for step in range(-2, 3):
        merged = [x for (s, _), xs in spreads.items() if s == step for x in xs]
        if not merged:
            continue
        real, model = [x[0] for x in merged], [x[2] for x in merged]
        ratio = statistics.median(a / b for a, b, in zip(real, model))
        out["spread"][str(step)] = {"n": len(merged), "median": statistics.median(real), "p90": pct(real, 0.9),
                                    "median_pct": statistics.median(x[1] for x in merged),
                                    "model_median": statistics.median(model), "median_real_over_model": ratio}
        lines.append(f"  step {step:>2}: n {len(merged):>5}  median {statistics.median(real):5.2f}  p90 {pct(real, 0.9):5.2f}  "
                     f"median {statistics.median(x[1] for x in merged):4.2f}% of mid  model median "
                     f"{statistics.median(model):4.2f}  real/model {ratio:4.2f}")
    lines += ["", "ATM (step 0) spread by time of day:"]
    for bucket in ("09:15-10:00", "10:00-12:00", "12:00-14:00", "14:00-15:30"):
        xs = spreads.get((0, bucket), [])
        if xs:
            lines.append(f"  {bucket}: n {len(xs):>4}  median {statistics.median(x[0] for x in xs):5.2f}  "
                         f"p90 {pct([x[0] for x in xs], 0.9):5.2f}")
    lines += ["", "First-order break-even index move (spread + charges + theta) / |delta|, points:"]
    for step in range(-2, 3):
        cells = []
        for h in HORIZONS:
            xs = hurdles.get((step, h), [])
            if xs:
                out["hurdle_points"][f"{step}:{h}"] = {"n": len(xs), "median": statistics.median(xs), "p90": pct(xs, 0.9)}
                cells.append(f"{h}m med {statistics.median(xs):5.1f} p90 {pct(xs, 0.9):5.1f}")
        if cells:
            lines.append(f"  step {step:>2}: " + " | ".join(cells))
    lines += ["", "Lab index-screen cost model for comparison: 4 pts + 5 pts/hour (9 pts at 60 min).",
              "Limits: first-order (gamma, IV change, slippage beyond the quoted spread and queue position",
              "ignored); top-of-book only, size not checked against quote size; 5-minute snapshots."]
    return out, "\n".join(lines)


def main() -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    settings = load_settings()
    data_dir = settings.storage.data_path()
    result, text = report(*study(data_dir, settings))
    folder = settings.storage.research_path() / "quote_study"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "quote_study.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    (folder / "quote_study.txt").write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
