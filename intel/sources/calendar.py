"""Economic calendar from a validated MANUAL import of official schedules.

Official calendars (RBI, MoSPI, Federal Reserve, BLS) publish dates on web pages
and PDFs whose layout changes; a scraper would fail silently. Instead each event
is entered by hand from the official page, with its URL and retrieval date, and
this module validates every row strictly. Nothing is inferred:

* the local date and time are stored in the SOURCE's own time zone (IANA name)
  and converted, so no UTC offset is typed by hand;
* a time is left blank when the official source does not publish one — then
  `source_time` is None and only the date is recorded;
* `time_status` says whether a time is OFFICIAL or merely CONVENTIONAL_UNVERIFIED;
* forecast/consensus/actual columns are refused: this is a schedule, not data;
* `available_at` is set only from an explicit `published_at` column, never guessed.

A row whose content changes produces a new revision in the store.

Certainty is kept in separate, explicit dimensions (Phase 2):
  date      VERIFIED (status CONFIRMED/RESCHEDULED/CANCELLED, from the official page)
            or TENTATIVE (status TENTATIVE)
  time      OFFICIAL / CONVENTIONAL_UNVERIFIED / NOT_PUBLISHED (time_status)
  lifecycle SCHEDULED / RESCHEDULED / CANCELLED
A RESCHEDULED or CANCELLED row needs a `change_note`; a rescheduled event keeps
its own event_id and may name the row it replaces in `supersedes`. Changes are
made by editing the CSV; each change is appended as a new revision, never
overwriting the earlier one. A conventional time is never upgraded to OFFICIAL
by this code: only a person who read the official source may change it.
"""

import csv
import hashlib
from datetime import date, datetime, time as dtime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from intel.store import make_record

NAME = "calendar"
CATEGORIES = {"RBI_MPC", "IN_CPI", "IN_GDP", "IN_IIP", "FOMC", "US_CPI", "US_EMPLOYMENT",
              "BUDGET", "OTHER"}
STATUSES = {"CONFIRMED", "TENTATIVE", "RESCHEDULED", "CANCELLED"}
TIME_STATUSES = {"OFFICIAL", "CONVENTIONAL_UNVERIFIED", "NOT_PUBLISHED"}
REQUIRED = ("event_id", "category", "country", "title", "scheduled_date", "scheduled_time",
            "timezone", "time_status", "status", "source_name", "source_url", "retrieved_on",
            "verified_by", "notes")
OPTIONAL = ("published_at", "change_note", "supersedes")
# Monthly releases whose coverage the maintenance report checks.
MONTHLY = ("IN_CPI", "US_CPI", "US_EMPLOYMENT")
STALE_RETRIEVAL_DAYS = 45
FORBIDDEN = {"consensus", "forecast", "expected", "estimate", "actual", "previous", "prior"}


class CalendarError(ValueError):
    pass


def _row_error(number, message):
    return CalendarError(f"calendar row {number}: {message}")


def load_events(path: Path) -> list[dict]:
    """Parse and validate the manual calendar. Raises on the first invalid row."""
    path = Path(path)
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(line for line in handle if not line.startswith("#"))
        columns = set(reader.fieldnames or [])
        bad = {c for c in columns if c.strip().lower() in FORBIDDEN}
        if bad:
            raise CalendarError(f"forecast/consensus columns are not allowed: {sorted(bad)}")
        missing = set(REQUIRED) - columns
        unknown = columns - set(REQUIRED) - set(OPTIONAL)
        if missing or unknown:
            raise CalendarError(f"columns missing {sorted(missing)} / unknown {sorted(unknown)}")
        events, ids = [], set()
        for number, row in enumerate(reader, start=2):
            row = {k: (v or "").strip() for k, v in row.items()}
            events.append(_validate(row, number, ids))
    for event in events:
        if event.get("supersedes") and event["supersedes"] not in ids:
            raise CalendarError(f"{event['event_id']}: supersedes unknown event {event['supersedes']}")
    return events


def certainty(event) -> dict:
    lifecycle = {"RESCHEDULED": "RESCHEDULED", "CANCELLED": "CANCELLED"}.get(event["status"], "SCHEDULED")
    return {"date": "TENTATIVE" if event["status"] == "TENTATIVE" else "VERIFIED",
            "time": event["time_status"], "lifecycle": lifecycle}


def _validate(row, number, ids):
    if not row["event_id"] or row["event_id"] in ids:
        raise _row_error(number, "event_id missing or duplicated")
    ids.add(row["event_id"])
    if row["category"] not in CATEGORIES:
        raise _row_error(number, f"unknown category {row['category']}")
    if row["status"] not in STATUSES or row["time_status"] not in TIME_STATUSES:
        raise _row_error(number, "invalid status or time_status")
    try:
        zone = ZoneInfo(row["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        raise _row_error(number, f"unknown timezone {row['timezone']}") from None
    try:
        day = date.fromisoformat(row["scheduled_date"])
        date.fromisoformat(row["retrieved_on"])
    except ValueError:
        raise _row_error(number, "dates must be YYYY-MM-DD") from None
    scheduled_at = None
    if row["scheduled_time"]:
        if row["time_status"] == "NOT_PUBLISHED":
            raise _row_error(number, "a time is given but time_status says NOT_PUBLISHED")
        try:
            clock = dtime.fromisoformat(row["scheduled_time"])
        except ValueError:
            raise _row_error(number, "scheduled_time must be HH:MM") from None
        scheduled_at = datetime.combine(day, clock, zone)
    elif row["time_status"] != "NOT_PUBLISHED":
        raise _row_error(number, "no time given: time_status must be NOT_PUBLISHED")
    url = urlsplit(row["source_url"])
    if url.scheme != "https" or not url.hostname:
        raise _row_error(number, "source_url must be an https URL")
    if not row["source_name"] or not row["verified_by"]:
        raise _row_error(number, "source_name and verified_by are required")
    if row["status"] in ("RESCHEDULED", "CANCELLED") and not row.get("change_note"):
        raise _row_error(number, "RESCHEDULED/CANCELLED rows need a change_note")
    if row.get("supersedes") == row["event_id"]:
        raise _row_error(number, "an event cannot supersede itself")
    published = None
    if row.get("published_at"):
        try:
            published = datetime.fromisoformat(row["published_at"])
        except ValueError:
            raise _row_error(number, "published_at must be ISO-8601") from None
        if published.tzinfo is None:
            raise _row_error(number, "published_at must include a UTC offset")
    return dict(row, scheduled_at=scheduled_at, published_at=published)


class CalendarSource:
    name = NAME
    network = False

    def __init__(self, path: Path, clock=None):
        self.path = Path(path)

    def poll(self, now: datetime) -> list[dict]:
        events = load_events(self.path)
        file_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        records = []
        for event in events:
            payload = {k: event[k] for k in ("category", "country", "title", "scheduled_date",
                                             "scheduled_time", "timezone", "time_status",
                                             "status", "notes")}
            payload.update(certainty=certainty(event), change_note=event.get("change_note") or None,
                           supersedes=event.get("supersedes") or None)
            flags = []
            if event["time_status"] == "CONVENTIONAL_UNVERIFIED":
                flags.append("TIME_CONVENTIONAL_NOT_CONFIRMED")
            if event["scheduled_at"] is None:
                flags.append("DATE_ONLY")
            records.append(make_record(
                NAME, event["event_id"], payload,
                observed_at=now, collected_at=now,
                source_time=event["scheduled_at"],          # None when no official time
                available_at=event["published_at"],         # None unless the source states it
                collection_mode="MANUAL", quality_flags=flags,
                provenance={"method": "manual_import", "file": self.path.name,
                            "file_sha256": file_sha, "source_name": event["source_name"],
                            "source_url": event["source_url"],
                            "retrieved_on": event["retrieved_on"],
                            "verified_by": event["verified_by"]}))
        return records


def upcoming(events: list[dict], now: datetime, horizon_hours: float) -> list[dict]:
    """Events with an official or conventional time within [now, now + horizon]."""
    out = []
    for event in events:
        at = event["scheduled_at"]
        if event["status"] == "CANCELLED":
            continue
        if at is not None and 0 <= (at - now).total_seconds() <= horizon_hours * 3600:
            out.append(event)
    return sorted(out, key=lambda e: e["scheduled_at"])


def maintenance_report(events: list[dict], today: date, horizon_days: int = 90) -> dict:
    """What a person must check next. Read-only; never edits the calendar."""
    report = {"stale_retrievals": [], "tentative_within_21_days": [],
              "conventional_time_within_14_days": [], "date_only_within_14_days": [],
              "monthly_gaps": []}
    for e in events:
        day = date.fromisoformat(e["scheduled_date"])
        ahead = (day - today).days
        if e["status"] == "CANCELLED" or ahead < 0:
            continue
        if (today - date.fromisoformat(e["retrieved_on"])).days > STALE_RETRIEVAL_DAYS:
            report["stale_retrievals"].append(e["event_id"])
        if e["status"] == "TENTATIVE" and ahead <= 21:
            report["tentative_within_21_days"].append(e["event_id"])
        if e["time_status"] == "CONVENTIONAL_UNVERIFIED" and ahead <= 14:
            report["conventional_time_within_14_days"].append(e["event_id"])
        if e["time_status"] == "NOT_PUBLISHED" and ahead <= 14:
            report["date_only_within_14_days"].append(e["event_id"])
    months = sorted({(today.year + (today.month - 1 + i) // 12, (today.month - 1 + i) % 12 + 1)
                     for i in range(horizon_days // 30 + 1)})
    for category in MONTHLY:
        have = {(date.fromisoformat(e["scheduled_date"]).year, date.fromisoformat(e["scheduled_date"]).month)
                for e in events if e["category"] == category and e["status"] != "CANCELLED"}
        for year, month in months:
            if (year, month) not in have:
                report["monthly_gaps"].append(f"{category} {year}-{month:02d}")
    return report
