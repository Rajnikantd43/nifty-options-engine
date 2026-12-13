"""Check a proposed CLAUDE PAPER DESK entry against the desk rules before it is written.

Rules enforced (paper only, nothing is sent to a broker):
- at most 3 ENTRY rows per day in data/<day>/claude_paper.csv
- valid finite prices/date/time, consistent ledger, no overlapping/backdated entry
- no entry after 14:30 (strictly later than 14:30 is rejected)
- stop on the loss side of entry, target on the profit side
- reward after cost >= 1.5 x risk, where cost is 9 index pts and is taken off the reward:
  (reward - 9) >= 1.5 * risk

Not enforced here: the entry band (needs bar data). claude_desk_state audits closed
bars for exit evidence before market reports/emails; it never writes an exit fill.

Usage:
    .venv\\Scripts\\python.exe scripts\\claude_paper_guard.py 2026-10-13 14:25 LONG 22590.2 22560 22651
"""

import csv
import math
import sys
from datetime import date, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.claude_desk_state import ledger_state, read_rows

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402
DATA = data_root()

MAX_ENTRIES = 3
NO_ENTRY_AFTER = "14:30"
COST_PTS = 9.0
MIN_REWARD_TO_RISK = 1.5


def entries_taken(day):
    """Count ENTRY rows already written for the day."""
    path = DATA / day / "claude_paper.csv"
    if not path.exists():
        return 0
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return sum(1 for row in csv.DictReader(fh) if row.get("action", "").strip().upper() == "ENTRY")


def check_entry(day, time_hhmm, direction, entry, stop, target):
    """Return (ok, reasons). ok is True only when no rule is broken."""
    reasons = []
    try:
        date.fromisoformat(day)
        if time.fromisoformat(time_hhmm).strftime("%H:%M") != time_hhmm or time_hhmm < "09:15":
            raise ValueError()
        if not all(math.isfinite(v) and v > 0 for v in (entry, stop, target)):
            raise ValueError()
        ledger_rows = read_rows(DATA / day / "claude_paper.csv", ('recorded_at_ist', 'action'))
        ledger = ledger_state(ledger_rows)
    except (ValueError, TypeError, OSError, csv.Error):
        return False, ["invalid date, time, price or unreadable ledger"]
    used = ledger['entries']
    if any(row.get('recorded_at_ist', '') > time_hhmm for row in ledger_rows):
        reasons.append("proposed entry predates an existing ledger event")
    if ledger['state'] != 'FLAT':
        reasons.append("existing desk position or ledger inconsistency must be reconciled before ENTRY")
    if used >= MAX_ENTRIES:
        reasons.append(f"entry limit reached ({used} of {MAX_ENTRIES} used)")
    if time_hhmm > NO_ENTRY_AFTER:
        reasons.append(f"entry time {time_hhmm} is after {NO_ENTRY_AFTER}")

    direction = direction.upper()
    if direction == "LONG":
        risk = entry - stop
        reward = target - entry
        if risk <= 0:
            reasons.append("stop must be below entry for a LONG")
        if reward <= 0:
            reasons.append("target must be above entry for a LONG")
    elif direction == "SHORT":
        risk = stop - entry
        reward = entry - target
        if risk <= 0:
            reasons.append("stop must be above entry for a SHORT")
        if reward <= 0:
            reasons.append("target must be below entry for a SHORT")
    else:
        return False, [f"unknown direction: {direction}"]

    if risk > 0 and reward > 0:
        if (reward - COST_PTS) < MIN_REWARD_TO_RISK * risk:
            reasons.append(
                f"reward after cost {reward - COST_PTS:.1f} < {MIN_REWARD_TO_RISK} x risk {risk:.1f}")
    return not reasons, reasons


def main(argv):
    if len(argv) != 7:
        print(__doc__)
        return 2
    _, day, time_hhmm, direction, entry, stop, target = argv
    ok, reasons = check_entry(day, time_hhmm, direction, float(entry), float(stop), float(target))
    if ok:
        print(f"OK: {direction} entry {entry} allowed ({entries_taken(day)} of {MAX_ENTRIES} used)")
        return 0
    print("REJECT: " + "; ".join(reasons))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
