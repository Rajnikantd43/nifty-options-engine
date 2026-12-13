"""Exchange trading days for the venues behind global-index daily bars.

`is_trading_day` answers True / False / None. None means UNKNOWN: the date is
outside the range covered by the hand-entered, sourced holiday list
(`intel/exchange_holidays.json`). An unknown day is never assumed to be open.
Weekends are closed for every venue listed here.
"""

import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

HOLIDAYS_FILE = Path(__file__).resolve().parent / "exchange_holidays.json"


class HolidayDataError(ValueError):
    pass


@lru_cache(maxsize=4)
def load_holidays(path: str = str(HOLIDAYS_FILE)) -> dict:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    venues = {}
    for name, v in document.get("venues", {}).items():
        try:
            start, end = date.fromisoformat(v["covered_from"]), date.fromisoformat(v["covered_to"])
            closed = {date.fromisoformat(d) for d in v["closed"]}
        except (KeyError, ValueError, TypeError):
            raise HolidayDataError(f"{name}: malformed holiday entry") from None
        if not v.get("source_url", "").startswith("https://") or not v.get("basis") or end < start:
            raise HolidayDataError(f"{name}: needs an https source, a basis and a valid range")
        if any(not start <= d <= end for d in closed):
            raise HolidayDataError(f"{name}: a closed date lies outside its covered range")
        venues[name] = {"start": start, "end": end, "closed": frozenset(closed), "basis": v["basis"],
                        "source_url": v["source_url"], "early_close": dict(v.get("early_close", {}))}
    return venues


def is_trading_day(venue: str, day: date, path: str = str(HOLIDAYS_FILE)):
    if day.weekday() >= 5:
        return False
    info = load_holidays(path).get(venue)
    if info is None or not info["start"] <= day <= info["end"]:
        return None
    return day not in info["closed"]


def expected_sessions(venue: str, first: date, last: date, path: str = str(HOLIDAYS_FILE)):
    """Trading days in [first, last], or None if any day in the range is UNKNOWN."""
    days, cursor = [], first
    while cursor <= last:
        state = is_trading_day(venue, cursor, path)
        if state is None:
            return None
        if state:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def basis(venue: str, path: str = str(HOLIDAYS_FILE)):
    info = load_holidays(path).get(venue)
    return info["basis"] if info else None
