"""Read-only desk reconciliation. Bar touches are evidence, never invented fills.

Ledger times are legacy candle labels, not trustworthy execution timestamps.
Only bars strictly after the entry label are checked. A stop/target touch requires
review; this does not choose a new close-versus-touch execution rule for the desk.
"""
import csv
import math
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402


def read_rows(path, required=()):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not set(required).issubset(reader.fieldnames or ()):
            raise ValueError('required ledger/candle columns missing')
        return list(reader)


def ledger_state(rows):
    position = None
    errors, warnings = [], []
    previous = ""
    entries = 0
    for row in rows:
        action = row.get("action", "").strip().upper()
        if action not in {"PLAN", "WAIT", "CANCEL", "ENTRY", "HOLD", "EXIT"}:
            errors.append("unknown ledger action")
        stamp = row.get("recorded_at_ist", "").strip()
        try:
            if time.fromisoformat(stamp).strftime("%H:%M") != stamp:
                raise ValueError()
        except ValueError:
            errors.append("invalid ledger time")
            continue
        if previous and stamp < previous:
            warnings.append("ledger contains a backdated row; recording time is unknown")
        previous = stamp
        if action == "ENTRY":
            entries += 1
            if position is not None:
                errors.append("overlapping ENTRY without EXIT")
            position = row
        elif action == "EXIT":
            if position is None:
                errors.append("EXIT without open ENTRY")
            position = None
        elif action == "HOLD" and position is None:
            errors.append("HOLD without open ENTRY")
    return {"state": "INVALID" if errors else "OPEN" if position else "FLAT",
            "entries": entries, "position": position,
            "errors": list(dict.fromkeys(errors)), "warnings": list(dict.fromkeys(warnings))}


def audit(day, *, root=None, now=None):
    root = data_root() if root is None else root
    selected_day = date.fromisoformat(day)
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        raise ValueError("audit requires timezone-aware now")
    now = now.astimezone(IST)
    try:
        result = ledger_state(read_rows(root / day / "claude_paper.csv", ('recorded_at_ist', 'action')))
        raw_bars = read_rows(root / day / "candles_5m.csv", ('timestamp', 'instrument_key', 'interval_minutes', 'high', 'low', 'close', 'closed'))
        bars = {}
        for row in raw_bars:
            stamp = datetime.fromisoformat(row["timestamp"])
            if stamp.tzinfo is None:
                raise ValueError("naive candle time")
            stamp = stamp.astimezone(IST)
            if (stamp.date() != selected_day or row.get("closed") != "true"
                    or row.get("instrument_key") != "NSE_INDEX|Nifty 50"
                    or row.get("interval_minutes") != "5"
                    or not time(9, 15) <= stamp.time() <= time(15, 25)
                    or stamp + timedelta(minutes=5) > now):
                continue
            hi, lo, close = (float(row[k]) for k in ("high", "low", "close"))
            if not all(math.isfinite(v) and v > 0 for v in (hi, lo, close)) or not lo <= close <= hi:
                raise ValueError("invalid candle prices")
            bars[stamp] = (hi, lo, close)
        last = max(bars, default=None)
        result["last_closed_bar"] = last.isoformat() if last else None
        active = selected_day == now.date() and time(9, 20) <= now.time() <= time(15, 30)
        result["data_status"] = ("MISSING" if last is None else "STALE" if active and
                                 now - (last + timedelta(minutes=5)) > timedelta(minutes=10) else "AVAILABLE")
        position = result.pop("position")
        result["exit_evidence"] = None
        result["rule"] = "STOP touch before TARGET touch on closed bars; evidence only, no assumed fill"
        if position and result["state"] != "INVALID":
            entry, stop, target = (float(position[k]) for k in ("entry", "stop", "target"))
            long = position["direction"] == "LONG"
            if (position["direction"] not in ("LONG", "SHORT")
                    or not all(math.isfinite(v) and v > 0 for v in (entry, stop, target))
                    or not (stop < entry < target if long else target < entry < stop)):
                raise ValueError("invalid position prices/direction")
            entry_time = time.fromisoformat(position["recorded_at_ist"])
            prior = None
            for stamp, (hi, lo, close) in sorted(bars.items()):
                if stamp.time() <= entry_time:
                    continue
                if prior is None and (datetime.combine(selected_day, entry_time, IST) + timedelta(minutes=5) < stamp):
                    result["warnings"].append("missing bars after entry; exit ordering may be incomplete")
                elif prior is not None and stamp - prior > timedelta(minutes=5):
                    result["warnings"].append("missing bars while position open; exit ordering may be incomplete")
                prior = stamp
                stop_hit = lo <= stop if long else hi >= stop
                target_hit = hi >= target if long else lo <= target
                reason = "STOP_TOUCH" if stop_hit else "TARGET_TOUCH" if target_hit else "END_OF_DAY" if stamp.time() >= time(15, 10) else None
                if reason:
                    result["state"] = "EXIT_REVIEW_REQUIRED"
                    result["exit_evidence"] = {"bar_start": stamp.isoformat(), "known_at": (stamp + timedelta(minutes=5)).isoformat(),
                                               "reason": reason, "both_touched": stop_hit and target_hit,
                                               "close": close, "fill_price": None}
                    break
            if any(w.startswith('missing bars') for w in result['warnings']):
                result['data_status'] = 'INCOMPLETE'
        return result
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        return {"state": "INVALID", "data_status": "UNKNOWN", "errors": [type(error).__name__],
                "warnings": [], "exit_evidence": None}
