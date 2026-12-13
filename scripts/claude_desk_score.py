"""Score the CLAUDE PAPER DESK predictions from stored 5-minute bars.

Rule (from the journal header, data/<day>/claude_predictions.csv):
- price_at_due = close of the 5m candle that ends at/after the due time.
  A bar is stamped with its OPEN time, so the candle covers [stamp, stamp + 5 min).
- Only real bars count. Bars stamped after 15:10 are synthetic flat bars in the
  store (no real trading after 15:10 since 2026-08-03), so a call whose due candle
  is stamped after 15:10 is UNRESOLVED, not scored.
- UP is right if move > +10, DOWN is right if move < -10, SIDEWAYS is right if |move| <= 25.
- in_range = price_at_due inside [range_low, range_high].

This script never edits the hand-kept journal. It writes a separate scored file.

Usage:
    .venv\\Scripts\\python.exe scripts\\claude_desk_score.py 2026-10-13
"""

import csv
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402
DATA = data_root()

BAR_MINUTES = 5
LAST_REAL_STAMP = "15:10"  # last bar stamp with real trading in the store
UP_THRESHOLD = 10.0
SIDEWAYS_BAND = 25.0


def _hhmm(text):
    return datetime.strptime(text, "%H:%M").time()


def load_bars(path, day):
    """Return [(stamp_time, close)] for one trading day from a candles_5m.csv file, sorted by time."""
    bars = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            stamp = datetime.fromisoformat(row["timestamp"])
            if stamp.strftime("%Y-%m-%d") != day:
                continue
            bars.append((stamp.strftime("%H:%M"), float(row["close"])))
    bars.sort()
    return bars


def due_bar(bars, due_hhmm):
    """First bar whose candle ends at/after due. Returns (stamp, close, is_real)."""
    due = _hhmm(due_hhmm)
    for stamp, close in bars:
        end = (datetime.combine(datetime.min, _hhmm(stamp)) + timedelta(minutes=BAR_MINUTES)).time()
        if end >= due:
            return stamp, close, stamp <= LAST_REAL_STAMP
    return None, None, False


def classify(direction, move):
    if direction == "UP":
        return "RIGHT" if move > UP_THRESHOLD else "WRONG"
    if direction == "DOWN":
        return "RIGHT" if move < -UP_THRESHOLD else "WRONG"
    if direction == "SIDEWAYS":
        return "RIGHT" if abs(move) <= SIDEWAYS_BAND else "WRONG"
    raise ValueError(f"unknown direction: {direction}")


def score_call(call, bars):
    """Score one journal row. Returns a dict with the recomputed result."""
    stamp, close, real = due_bar(bars, call["due_ist"])
    base = {"made_at_ist": call["made_at_ist"], "due_ist": call["due_ist"],
            "direction": call["direction"], "bar_stamp": stamp or ""}
    if stamp is None:
        return {**base, "price_at_due": "", "move": "", "direction_result": "PENDING",
                "in_range_result": "PENDING", "note": "due time is after the last stored bar"}
    if not real:
        return {**base, "price_at_due": "", "move": "", "direction_result": "UNRESOLVED",
                "in_range_result": "UNRESOLVED", "note": "due candle is after the 15:10 cut-off"}
    price_at_call = float(call["price_at_call"])
    move = close - price_at_call
    low, high = float(call["range_low"]), float(call["range_high"])
    inside = low <= close <= high
    return {**base, "price_at_due": f"{close:.2f}", "move": f"{move:+.1f}",
            "direction_result": classify(call["direction"], move),
            "in_range_result": "YES" if inside else "NO", "note": ""}


def score_day(day):
    day_dir = DATA / day
    bars = load_bars(day_dir / "candles_5m.csv", day)
    with open(day_dir / "claude_predictions.csv", newline="", encoding="utf-8-sig") as fh:
        calls = [r for r in csv.DictReader(line for line in fh if not line.startswith("#"))]
    return [score_call(c, bars) for c in calls]


def summarise(results):
    scored = [r for r in results if r["direction_result"] not in ("UNRESOLVED", "PENDING")]
    right = sum(1 for r in scored if r["direction_result"] == "RIGHT")
    inside = sum(1 for r in scored if r["in_range_result"] == "YES")
    unresolved = sum(1 for r in results if r["direction_result"] == "UNRESOLVED")
    pending = sum(1 for r in results if r["direction_result"] == "PENDING")
    return {"calls": len(results), "scored": len(scored), "unresolved": unresolved, "pending": pending,
            "direction_right": right, "in_range": inside}


def main(argv):
    day = argv[1] if len(argv) > 1 else "2026-10-13"
    results = score_day(day)
    out = DATA / day / "claude_predictions_scored.csv"
    fields = ["made_at_ist", "due_ist", "direction", "bar_stamp", "price_at_due", "move",
              "direction_result", "in_range_result", "note"]
    with open(out, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(results)
    s = summarise(results)
    print(f"{day}: calls={s['calls']} scored={s['scored']} unresolved={s['unresolved']} pending={s['pending']}")
    print(f"direction right {s['direction_right']}/{s['scored']}, in range {s['in_range']}/{s['scored']}")
    print(f"wrote {out}")


if __name__ == "__main__":
    main(sys.argv)
