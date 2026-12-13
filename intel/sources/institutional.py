"""FII / DII daily activity from Upstox (/v2/market/fii and /v2/market/dii).

Owner-approved 2026-10-14. Validated live the same day: one request per kind returns
30 daily rows per segment. Observed semantics (not in Upstox's docs):
* amounts (buy, sell, OI value) are in Rs crore, not rupees;
* `time_stamp` is 00:00 IST of the session date;
* `from` returns the 30 trading days ENDING on that date.
FII segments: cash, index futures (long/short), index options (call/put long/short),
stock futures, stock options. DII: cash only. Data starts 2026-04-01.

Point-in-time: NSE publishes a session's figures in the evening. A row first seen
within `live_window_hours` after its session's 15:30 close is LIVE with
available_at = when we saw it. Anything older is BACKFILL (available_at None, not
point-in-time eligible), so history can never pose as something known in real time.
"""

from datetime import datetime, time as dtime, timedelta

from app.utils.time_utils import IST
from intel.store import make_record

NAME = "institutional_flows"
DEFAULT_LIVE_WINDOW_HOURS = 40         # covers the evening release and the next morning
FIELDS = ("buy_amount", "sell_amount", "buy_contracts", "sell_contracts", "oi_contracts", "oi_amount",
          "total_long_contracts", "total_short_contracts", "total_call_long_contracts",
          "total_put_long_contracts", "total_call_short_contracts", "total_put_short_contracts")


class InstitutionalSchemaError(ValueError):
    pass


def _session_date(stamp_ms):
    if not isinstance(stamp_ms, (int, float)) or stamp_ms <= 0:
        raise InstitutionalSchemaError("time_stamp missing")
    return datetime.fromtimestamp(stamp_ms / 1000, IST).date()


def records(payload, kind, now, *, backfill=False, live_window_hours=DEFAULT_LIVE_WINDOW_HOURS):
    data = payload.get("data")
    if not isinstance(data, dict) or not data:
        raise InstitutionalSchemaError("no data object")
    out = []
    for segment, rows in data.items():
        if not isinstance(rows, list):
            raise InstitutionalSchemaError("segment rows are not a list")
        for row in rows:
            if not isinstance(row, dict):
                raise InstitutionalSchemaError("row is not an object")
            day = _session_date(row.get("time_stamp"))
            if day > now.astimezone(IST).date():
                continue                                    # never store a future-dated row
            values = {k: row.get(k) for k in FIELDS}
            if any(v is not None and not isinstance(v, (int, float)) for v in values.values()):
                raise InstitutionalSchemaError("non-numeric field")
            close = datetime.combine(day, dtime(15, 30), IST)
            late = (now - close).total_seconds() > live_window_hours * 3600
            mode = "BACKFILL" if backfill or late else "LIVE"
            buy, sell = values["buy_amount"], values["sell_amount"]
            payload_out = {"kind": kind.upper(), "segment": segment, "session_date": day.isoformat(),
                           "units": "INR_CRORE (observed; provider docs say INR)", **values,
                           "net_amount": round(buy - sell, 2) if buy is not None and sell is not None else None}
            out.append(make_record(
                NAME, f"{kind.upper()}|{segment}|{day.isoformat()}", payload_out,
                observed_at=now, collected_at=now, source_time=None,
                available_at=now if mode == "LIVE" else None, collection_mode=mode,
                quality_flags=["UNITS_INFERRED_CRORE", "PUBLICATION_TIME_UNKNOWN"]
                + (["FIRST_SEEN_LATE"] if late and not backfill else []),
                provenance={"method": "rest_daily", "provider": "upstox", "endpoint": f"v2/market/{kind}",
                            "backfill": mode == "BACKFILL"}))
    return out


class InstitutionalFlowsSource:
    """One request per poll, alternating FII and DII (latest 30 sessions each)."""
    name = NAME
    network = True

    def __init__(self, client, options=None):
        options = options or {}
        self.client = client
        self.gate = client.gate
        self.live_window = float(options.get("live_window_hours", DEFAULT_LIVE_WINDOW_HOURS))
        self.kinds = ("fii", "dii")
        self._next = 0

    def poll(self, now):
        kind = self.kinds[self._next % len(self.kinds)]
        self._next += 1
        return records(self.client.institutional(kind), kind, now, live_window_hours=self.live_window)


def backfill(client, store, start, end, now, step_days=35):
    """Explicit history load from `start` to `end`: BACKFILL records only.
    Each request returns the 30 trading days ending on its anchor date."""
    written = requests = 0
    anchor = end
    # Sessions still inside the live window are left to the collector, which stores
    # them as LIVE (point-in-time); a BACKFILL copy first would shadow that record.
    live_cutoff = (now - timedelta(hours=DEFAULT_LIVE_WINDOW_HOURS)).astimezone(IST).date()
    while anchor >= start - timedelta(days=step_days):
        for kind in ("fii", "dii"):
            client.gate.arm()
            requests += 1
            for r in records(client.institutional(kind, anchor), kind, now, backfill=True):
                day = r["payload"]["session_date"]
                if start.isoformat() <= day < live_cutoff.isoformat() and store.append(r, now=now):
                    written += 1
        anchor -= timedelta(days=step_days)
    return written, requests
