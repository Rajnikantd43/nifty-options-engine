"""Asia/Kolkata time arithmetic.

Every timestamp that crosses a module boundary is timezone-aware and in IST.
Naive datetimes are rejected rather than silently localised, because a silent
localisation is exactly how look-ahead bugs enter a trading system.
"""

from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:  # pragma: no cover - environment failure
    # Windows has no system IANA database. Fail loudly here rather than let a
    # UTC fallback silently shift every candle boundary by 5h30m.
    raise RuntimeError(
        "The Asia/Kolkata time zone is unavailable. Install the tzdata package: "
        "python -m pip install -r requirements.txt"
    ) from None


class TimeError(ValueError):
    """A timestamp was naive, or in the wrong zone, where IST was required."""


def now_ist() -> datetime:
    """Current wall-clock time in IST."""
    return datetime.now(IST)


def require_aware(moment: datetime) -> datetime:
    """Return `moment` converted to IST, refusing naive input."""
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise TimeError("A timezone-aware datetime is required; got a naive one.")
    return moment.astimezone(IST)


def to_ist(moment: datetime) -> datetime:
    """Alias of `require_aware`, used where the intent is conversion."""
    return require_aware(moment)


def from_epoch_millis(millis: int | float) -> datetime:
    """Convert an Upstox epoch-millisecond field to IST."""
    return datetime.fromtimestamp(float(millis) / 1000.0, tz=IST)


def to_epoch_millis(moment: datetime) -> int:
    return int(require_aware(moment).timestamp() * 1000)


def parse_iso(text: str) -> datetime:
    """Parse an Upstox ISO-8601 candle timestamp, e.g. 2026-09-28T09:15:00+05:30."""
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise TimeError("Timestamp is not valid ISO-8601.") from None
    if parsed.tzinfo is None:
        # Upstox always sends an offset; a missing one means a malformed payload.
        raise TimeError("Candle timestamp has no UTC offset.")
    return parsed.astimezone(IST)


def isoformat(moment: datetime) -> str:
    """Canonical string written to every CSV: IST, second precision, with offset."""
    return require_aware(moment).replace(microsecond=0).isoformat()


def floor_to_interval(moment: datetime, minutes: int) -> datetime:
    """Start of the interval containing `moment`.

    Buckets are anchored to the hour, so a 5-minute interval yields
    :00 :05 :10 ... and never drifts with process start time.
    """
    if minutes <= 0 or 60 % minutes != 0:
        raise TimeError("Interval minutes must be a positive divisor of 60.")
    moment = require_aware(moment)
    return moment.replace(
        minute=(moment.minute // minutes) * minutes, second=0, microsecond=0
    )


def next_boundary(moment: datetime, minutes: int) -> datetime:
    """First interval boundary strictly after `moment`.

    Used by the scheduler instead of `sleep(300)`, which drifts.
    """
    return floor_to_interval(moment, minutes) + timedelta(minutes=minutes)


def candle_close_time(candle_start: datetime, minutes: int) -> datetime:
    """The instant a candle becomes final and may be analysed."""
    return require_aware(candle_start) + timedelta(minutes=minutes)


def combine(day: date, clock: dtime) -> datetime:
    """Build an IST datetime from a trading date and a configured session time."""
    return datetime.combine(day, clock, tzinfo=IST)


def regular_session_interval(start: datetime, minutes: int) -> bool:
    """A whole bar within normal NSE 09:15–15:30 IST hours.

    This classifies observations, not whether the exchange is open. The broker
    calendar remains the entry authority; special-session analysis is unsupported.
    """
    start = require_aware(start)
    return (minutes > 0 and combine(start.date(), dtime(9, 15)) <= start
            and start + timedelta(minutes=minutes) <= combine(start.date(), dtime(15, 30)))


def seconds_between(earlier: datetime, later: datetime) -> float:
    return (require_aware(later) - require_aware(earlier)).total_seconds()


def age_seconds(moment: datetime | None, reference: datetime | None = None) -> float:
    """Age of a data point. `None` is infinitely old, which fails freshness checks."""
    if moment is None:
        return float("inf")
    return seconds_between(moment, reference if reference is not None else now_ist())


def trading_date(moment: datetime | None = None) -> date:
    """The IST calendar date used to name today's data folder."""
    return require_aware(moment if moment is not None else now_ist()).date()
