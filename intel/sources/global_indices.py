"""Global index observations from Upstox GLOBAL_INDEX instruments.

Phase 0 evidence (2026-10-10): the global master lists the instruments in
CATALOG; daily history for GLOBAL_INDEX|^GSPC returned 267 rows. Nothing else
was verified live, so every other instrument is marked UNVERIFIED until the
live-read validation in docs/INTEL.md is run with approval.

Rules enforced here:
* One request per poll (rotating over the configured tasks).
* Daily bars only for sessions that have CLOSED (exchange close + grace, in the
  exchange's own time zone, so DST is handled by zoneinfo). A forming bar is
  never stored.
* The provider stamps a daily bar with a date only (IST midnight). We do not
  pretend that is when it happened: `source_time` stays None and the
  conventional session close is kept in the payload, labelled as derived from
  exchange hours.
* A bar first seen long after its session closed (> live_window_hours) is
  stored as BACKFILL with no available_at and is not point-in-time eligible.
  An explicit backfill run is always BACKFILL.
* A quote whose last trade is older than `stale_after_seconds` is stored with
  status STALE and the flag LAST_SESSION_PRICE_NOT_LIVE — never as a live price.
* Exchange holidays come from intel/exchange_holidays.json (sourced, with a
  covered date range). A bar dated on a listed closure is stored INVALID; a
  day outside the covered range is flagged TRADING_DAY_UNKNOWN, never assumed.
* Intraday candles for global indices are not collected (support unverified).
"""

from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from app.utils.time_utils import IST
from intel import sessions
from intel.schema_check import check_candles
from intel.sources.common import epoch_ms, optional_number, quote_row, valid_ohlc
from intel.store import make_record

NAME = "global_indices"
CLOSE_GRACE = timedelta(minutes=30)
DEFAULT_LIVE_WINDOW_HOURS = 96          # covers a weekend plus a holiday
DEFAULT_LOOKBACK_DAYS = 7


@dataclass(frozen=True)
class Instrument:
    key: str
    master_name: str        # `name` in the Upstox global master, checked at runtime
    label: str
    exchange: str
    exchange_tz: str
    session_close: str      # conventional regular-session close, exchange local time
    currency: str
    identity: str           # how sure we are the provider series is what the label says
    daily_verified: bool    # daily history returned data in an approved live check


CATALOG = {i.key: i for i in (
    Instrument("GLOBAL_INDEX|^GSPC", "S&P", "S&P 500", "NYSE", "America/New_York", "16:00", "USD",
               "SYMBOL_CONVENTION_^GSPC", True),
    Instrument("GLOBAL_INDEX|^DJI", "DOW JONES", "Dow Jones Industrial Average", "NYSE",
               "America/New_York", "16:00", "USD", "SYMBOL_CONVENTION_^DJI", False),
    Instrument("GLOBAL_INDEX|IXIX", "US Tech 100", "US Tech 100 (provider name)", "UNVERIFIED",
               "America/New_York", "16:00", "USD", "UNVERIFIED_NOT_NDX_SYMBOL", False),
    Instrument("GLOBAL_INDEX|^N225", "NIKKEI 225", "Nikkei 225", "TSE", "Asia/Tokyo", "15:30", "JPY",
               "SYMBOL_CONVENTION_^N225", False),
    Instrument("GLOBAL_INDEX|^HSI", "HANG SENG", "Hang Seng", "HKEX", "Asia/Hong_Kong", "16:00", "HKD",
               "SYMBOL_CONVENTION_^HSI", False),
    Instrument("GLOBAL_INDEX|^FTSE", "FTSE 100", "FTSE 100", "LSE", "Europe/London", "16:30", "GBP",
               "SYMBOL_CONVENTION_^FTSE", False),
    Instrument("GLOBAL_INDEX|^GDAXI", "DAX", "DAX", "Xetra", "Europe/Berlin", "17:30", "EUR",
               "SYMBOL_CONVENTION_^GDAXI", False),
    Instrument("GLOBAL_INDEX|^FCHI", "CAC 40", "CAC 40", "Euronext Paris", "Europe/Paris", "17:30",
               "EUR", "SYMBOL_CONVENTION_^FCHI", False),
    # Near-continuous products: no single session close, so no daily-bar mode.
    Instrument("GLOBAL_INDEX|SGX NIFTY", "GIFT NIFTY", "GIFT Nifty", "NSE IX", "Asia/Kolkata", "",
               "INDEX_POINTS", "PROVIDER_KEY_RETAINS_SGX_NAME", False),
    Instrument("GLOBAL_INDEX|DOW FUTURES", "US 30", "US 30 (provider name)", "UNVERIFIED",
               "America/New_York", "", "USD", "UNVERIFIED_CFD_OR_FUTURES", False),
)}


# Venue whose holiday list (intel/exchange_holidays.json) governs each daily series.
VENUE = {"GLOBAL_INDEX|^GSPC": "NYSE", "GLOBAL_INDEX|^DJI": "NYSE", "GLOBAL_INDEX|IXIX": "NYSE",
         "GLOBAL_INDEX|^N225": "TSE", "GLOBAL_INDEX|^HSI": "HKEX", "GLOBAL_INDEX|^FTSE": "LSE",
         "GLOBAL_INDEX|^GDAXI": "XETRA", "GLOBAL_INDEX|^FCHI": "EURONEXT_PARIS"}


def verify_catalog(master_rows) -> dict:
    """Per catalog key: does the public master list it, under the expected name?"""
    by_key = {r.get("instrument_key"): r for r in master_rows if isinstance(r, dict)}
    report = {}
    for key, inst in CATALOG.items():
        row = by_key.get(key)
        if row is None:
            report[key] = {"state": "MISSING_FROM_MASTER"}
        elif row.get("name") != inst.master_name:
            report[key] = {"state": "NAME_MISMATCH", "master_name": row.get("name")}
        else:
            report[key] = {"state": "MASTER_MATCH", "master_name": row.get("name"),
                           "latency": row.get("latency"), "start_time": row.get("start_time"),
                           "end_time": row.get("end_time"), "country": row.get("country")}
    return report


def session_close_at(inst: Instrument, session_date):
    if not inst.session_close:
        return None
    return datetime.combine(session_date, dtime.fromisoformat(inst.session_close),
                            ZoneInfo(inst.exchange_tz))


def _base_flags(inst, mapping_state):
    venue_basis = sessions.basis(VENUE[inst.key]) if inst.key in VENUE else None
    flags = [f"HOLIDAYS_{venue_basis}" if venue_basis else "HOLIDAYS_NOT_MODELLED",
             f"IDENTITY_{inst.identity}"]
    flags.append("MAPPING_" + (mapping_state or "NOT_REVERIFIED"))
    if not inst.daily_verified:
        flags.append("DAILY_HISTORY_NOT_LIVE_VERIFIED")
    return flags


def daily_records(payload, inst: Instrument, now: datetime, *, backfill=False,
                  live_window_hours=DEFAULT_LIVE_WINDOW_HOURS, mapping_state=None):
    """Completed daily bars as records. Returns (records, rejected_count)."""
    if not inst.session_close:
        raise ValueError("instrument has no session close; daily bars not supported")
    check_candles(payload)
    rows = payload["data"]["candles"]
    bars, conflicts, rejected = {}, set(), 0
    for row in rows:
        try:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                raise ValueError
            stamp = datetime.fromisoformat(row[0])
            if stamp.tzinfo is None or stamp.year < 2000:
                raise ValueError
            day = stamp.date()
            close_at = session_close_at(inst, day)
            if day > now.astimezone(IST).date() + timedelta(days=1):
                raise ValueError                      # future-dated bar
            if now < close_at + CLOSE_GRACE:
                continue                              # session not finished: not a completed bar
            ohlc = valid_ohlc(*row[1:5])
            value = (row[0], ohlc, optional_number(row[5]) if len(row) > 5 else None)
            if day in bars and bars[day] != value:
                conflicts.add(day)
            bars[day] = value
        except (ValueError, TypeError, OverflowError):
            rejected += 1
    records = []
    for day, (raw_stamp, (o, h, l, c), volume) in sorted(bars.items()):
        if day in conflicts:
            rejected += 1
            continue
        close_at = session_close_at(inst, day)
        late = (now - close_at).total_seconds() > live_window_hours * 3600
        mode = "BACKFILL" if backfill or late else "LIVE"
        flags = _base_flags(inst, mapping_state) + ["SESSION_CLOSE_FROM_EXCHANGE_HOURS"]
        if volume is None:
            flags.append("VOLUME_MISSING")
        trading = sessions.is_trading_day(VENUE[inst.key], day) if inst.key in VENUE else None
        status = "OK"
        if trading is False:
            # A bar dated on a listed closure means the provider's date convention
            # differs from ours (or the list is wrong): never treat it as a session.
            status = "INVALID"
            flags.append("BAR_DATED_ON_LISTED_NON_TRADING_DAY")
        elif trading is None:
            flags.append("TRADING_DAY_UNKNOWN")
        payload_out = {
            "instrument_key": inst.key, "label": inst.label, "exchange": inst.exchange,
            "exchange_tz": inst.exchange_tz, "currency": inst.currency, "bar": "1D",
            "session_date": day.isoformat(), "session_close_at": close_at.isoformat(),
            "provider_timestamp": raw_stamp, "open": o, "high": h, "low": l, "close": c,
            "volume": volume,
        }
        records.append(make_record(
            NAME, f"{inst.key}|1D|{day.isoformat()}", payload_out,
            observed_at=now, collected_at=now, source_time=None, status=status,
            available_at=now if mode == "LIVE" else None, collection_mode=mode,
            quality_flags=flags + (["FIRST_SEEN_LATE"] if late and not backfill else []),
            provenance={"method": "rest_daily_candles", "provider": "upstox",
                        "endpoint": "v3/historical-candle days/1", "backfill": mode == "BACKFILL"}))
    return records, rejected


def quote_record(payload, inst: Instrument, now: datetime, stale_after_seconds: int,
                 mapping_state=None):
    row = quote_row(payload, inst.key)
    traded = epoch_ms(row.get("last_trade_time"), now)
    price = optional_number(row.get("last_price"))
    flags = _base_flags(inst, mapping_state)
    status = "OK"
    if traded is None:
        status = "INVALID"
        flags.append("LAST_TRADE_TIME_IMPLAUSIBLE")
    elif (now - traded).total_seconds() > stale_after_seconds:
        status = "STALE"
        flags.append("LAST_SESSION_PRICE_NOT_LIVE")
    if price is None or price <= 0:
        status = "INVALID"
        flags.append("PRICE_MISSING")
    ohlc = row.get("ohlc") if isinstance(row.get("ohlc"), dict) else {}
    body = {
        "instrument_key": inst.key, "label": inst.label, "currency": inst.currency,
        "last_price": price if price and price > 0 else None,
        "last_trade_time": traded.isoformat() if traded else None,
        "net_change": optional_number(row.get("net_change")),
        # Provider OHLC semantics (which session) are not documented for global indices.
        "provider_ohlc_unverified": {k: optional_number(ohlc.get(k)) for k in ("open", "high", "low", "close")},
        "volume": optional_number(row.get("volume")),
    }
    stamp = traded.isoformat() if traded else f"observed:{now.isoformat()}"
    return make_record(
        NAME, f"{inst.key}|Q|{stamp}", body, observed_at=now, collected_at=now,
        source_time=traded, available_at=now, status=status, collection_mode="LIVE",
        stale_after_seconds=stale_after_seconds, quality_flags=flags,
        provenance={"method": "rest_quote", "provider": "upstox", "endpoint": "v2/market-quote/quotes"})


class GlobalIndicesSource:
    """Options (intel_config.json -> sources.global_indices.options):
    daily: [keys], quote: [keys], lookback_days, live_window_hours, quote_stale_after_seconds."""
    name = NAME
    network = True

    def __init__(self, client, options: dict | None = None, mapping: dict | None = None):
        options = options or {}
        self.client = client
        self.gate = client.gate
        self.daily = [CATALOG[k] for k in options.get("daily", [])]
        self.quotes = [CATALOG[k] for k in options.get("quote", [])]
        for inst in self.daily:
            if not inst.session_close:
                raise ValueError(f"{inst.key}: daily mode needs a session close")
        self.lookback = int(options.get("lookback_days", DEFAULT_LOOKBACK_DAYS))
        self.live_window = float(options.get("live_window_hours", DEFAULT_LIVE_WINDOW_HOURS))
        self.quote_stale = int(options.get("quote_stale_after_seconds", 1200))
        self.mapping = mapping or {}          # verify_catalog() result, when a master is stored
        # Quotes are interleaved after every daily task so a quoted instrument
        # (GIFT) is refreshed often while each daily series is read a few times a day.
        self.tasks = []
        for inst in self.daily:
            self.tasks.append(("daily", inst))
            self.tasks.extend(("quote", q) for q in self.quotes)
        if not self.daily:
            self.tasks = [("quote", q) for q in self.quotes]
        self._next = 0

    def _mapping_state(self, inst):
        entry = self.mapping.get(inst.key)
        return entry["state"] if entry else None

    def poll(self, now: datetime) -> list[dict]:
        if not self.tasks:
            return []
        mode, inst = self.tasks[self._next % len(self.tasks)]
        self._next += 1
        state = self._mapping_state(inst)
        if state in ("MISSING_FROM_MASTER", "NAME_MISMATCH"):
            # Refuse to request an instrument whose identity no longer matches.
            return [make_record(NAME, f"{inst.key}|mapping|{now.isoformat()}", {"mapping": state},
                                observed_at=now, collected_at=now, status="INVALID",
                                collection_mode="LIVE", provenance={"method": "mapping_check"})]
        if mode == "quote":
            return [quote_record(self.client.quote(inst.key), inst, now, self.quote_stale, state)]
        today = now.astimezone(IST).date()
        payload = self.client.daily_candles(inst.key, today, today - timedelta(days=self.lookback))
        records, _ = daily_records(payload, inst, now, live_window_hours=self.live_window,
                                   mapping_state=state)
        return records

    def backfill(self, key: str, to_day, from_day, now: datetime) -> list[dict]:
        """Explicit historical load: every record is BACKFILL, plus a coverage record."""
        inst = CATALOG[key]
        payload = self.client.daily_candles(key, to_day, from_day)
        records, rejected = daily_records(payload, inst, now, backfill=True,
                                          mapping_state=self._mapping_state(inst))
        days = [r["payload"]["session_date"] for r in records]
        expected = sessions.expected_sessions(VENUE[key], from_day, to_day) if key in VENUE else None
        if expected is None:
            completeness, missing = "UNKNOWN_HOLIDAYS_NOT_COVERED", None
        else:
            missing = sorted({d.isoformat() for d in expected} - set(days))
            completeness = "COMPLETE" if not missing else "INCOMPLETE"
        records.append(make_record(
            NAME, f"{key}|backfill|{from_day}|{to_day}|{now.isoformat()}",
            {"requested_from": from_day.isoformat(), "requested_to": to_day.isoformat(),
             "bars": len(records), "rejected_or_conflicting": rejected,
             "first": days[0] if days else None, "last": days[-1] if days else None,
             "expected_sessions": len(expected) if expected is not None else None,
             "missing_sessions": missing, "completeness": completeness,
             "availability": "UNKNOWN_HISTORICAL_LOAD"},
            observed_at=now, collected_at=now, collection_mode="BACKFILL",
            provenance={"method": "backfill_summary", "provider": "upstox"}))
        return records
