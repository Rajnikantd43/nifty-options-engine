"""Round 6 of docs/STRATEGY_LAB.md: same entries, buy 100-point ITM instead of ATM.

Buying only. Compares V-ITM with round-2 V-BUY on exactly the same trades
(a trade counts only if both vehicles could be priced), weekly block bootstrap,
fingerprint-bound verdict.

    python -m research.screen --option-window      (round-2 inputs, if not present)
    python -m research.round6_itm
"""

import csv
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR  # noqa: E402
from research.evaluate import block_bootstrap  # noqa: E402
from research.manifest import fingerprint, record_assessment, write_manifest  # noqa: E402
from research.option_sim import IS_END, IS_START, ITM_POINTS, STALE, price_trade  # noqa: E402

STAGE = "option_round6_itm"
RULE = "IS n>=60, >=30 weeks, mean net Rs>0, weekly-block lower 95% bound>0 (rules 8, 9)"
OUT: list[str] = []


def say(text=""):
    OUT.append(text)
    print(text)


def describe(label, rows):
    mean, lo, hi, weeks, n, status = block_bootstrap(rows, value="net")
    nets = [r["net"] for r in rows]
    say(f"   {label:<7} n={n} weeks={weeks} win {sum(x > 0 for x in nets) / n * 100:5.1f}%  "
        f"mean Rs {mean:+7,.0f} [{lo:+,.0f}, {hi:+,.0f}] ({status})  total Rs {sum(nets):+9,.0f}  "
        f"worst Rs {min(nets):+8,.0f}")
    return n, weeks, mean, lo, status


def main() -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    settings = load_settings()
    names = ["S1", "S3", "S4", "S5"]
    constants = {"itm_points": ITM_POINTS, "half_spread": "max(0.05, 0.25%)",
                 "inputs": "screen --option-window"}
    prints = {n: fingerprint(STAGE, n, settings, [IS_START, IS_END], RULE, constants) for n in names}
    run_id = write_manifest(STAGE, settings, constants, prints)
    say("ROUND 6 - buy 100-point ITM vs ATM, same trades, REAL expired option prices")
    say(f"IS {IS_START} .. {IS_END} (exposed from 2025: candidate-only). {RULE}.")
    say("=" * 100)
    verdicts = {}
    for name in names:
        with open(HISTORY_DIR / "screens" / f"{name}_optwindow.csv", encoding="utf-8") as handle:
            trades = [r for r in csv.DictReader(handle) if IS_START <= r["day"] <= IS_END]
        paired_atm, paired_itm, skipped = [], [], 0
        for trade in trades:
            atm, _ = price_trade(trade, "BUY", settings)
            itm, _ = price_trade(trade, "ITM", settings)
            if atm is None or itm is None:
                skipped += 1
                continue
            paired_atm.append(atm)
            paired_itm.append(itm)
        say(f"{name}: {len(paired_itm)} trades priced in both (skipped {skipped})")
        if not paired_itm:
            verdicts[name] = False
            continue
        describe("ATM", paired_atm)
        n, weeks, mean, lo, status = describe("ITM-100", paired_itm)
        gain = statistics.fmean(i["net"] - a["net"] for i, a in zip(paired_itm, paired_atm))
        say(f"   ITM minus ATM per trade: Rs {gain:+,.0f}")
        verdicts[name] = n >= 60 and weeks >= 30 and mean > 0 and status == "OK" and lo > 0
        say(f"   verdict: {'PASS (candidate only)' if verdicts[name] else 'fail'}")
    record_assessment(STAGE, verdicts, prints, run_id, {"stale_prints_rejected": dict(STALE)})
    say(f"\nPassed IS: {[k for k, ok in verdicts.items() if ok] or 'none'}")
    (HISTORY_DIR / "reports" / "round6_itm.txt").write_text("\n".join(OUT), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
