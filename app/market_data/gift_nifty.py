"""Delayed GIFT Nifty context. Read-only, optional and isolated from live ticks."""
from copy import deepcopy
from datetime import datetime, timedelta
import math
import threading

from app.broker.upstox import UpstoxClient
from app.utils.time_utils import IST, now_ist, require_aware

KEY = "GLOBAL_INDEX|SGX NIFTY"
REFRESH_SECONDS = 120
QUOTE_MAX_AGE_SECONDS = 300
BAR_MAX_AGE_SECONDS = 600
# Upstox global instrument metadata specifies a 120-second refresh interval.
PROVIDER_REFRESH_SECONDS = 120
# GIFT adds information only about the overnight move into the open. After the
# first half hour of NSE trading its movement metrics are withheld.
OPENING_WINDOW = timedelta(minutes=30)
INTRADAY_REASON = "INTRADAY_SAME_MARKET: GIFT Nifty tracks NIFTY during NSE hours"


def positive(value):
    if isinstance(value, bool):
        raise ValueError("Invalid numeric value")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError("Invalid numeric value")
    return result


def quote_value(data, observed):
    matches = [row for label, row in data.items() if isinstance(row, dict) and
               (row.get("instrument_token") == KEY or label in {KEY, KEY.replace("|", ":")} )]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous GIFT quote")
    row = matches[0]
    stamp = datetime.fromtimestamp(positive(row.get("last_trade_time")) / 1000, IST)
    if stamp > observed:
        raise ValueError("Future quote")
    return {"price": positive(row.get("last_price")), "quote_time": stamp.isoformat()}


def closed_bars(rows, observed):
    """Validate 5m OHLC, omit forming/delayed bars and conflicting duplicates."""
    bars, conflicts = {}, set()
    cutoff = observed - timedelta(seconds=PROVIDER_REFRESH_SECONDS)
    for row in rows:
        try:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            start = require_aware(datetime.fromisoformat(row[0]))
            if start.second or start.microsecond or start.minute % 5:
                continue
            end = start + timedelta(minutes=5)
            if end > cutoff:
                continue
            opening, high, low, close = [positive(value) for value in row[1:5]]
            if high < max(opening, low, close) or low > min(opening, high, close):
                continue
            value = (opening, high, low, close)
            if end in bars and bars[end] != value:
                conflicts.add(end)
            bars[end] = value
        except (ValueError, TypeError, OverflowError):
            continue
    return [(end, values[-1]) for end, values in sorted(bars.items()) if end not in conflicts]


def movement(start, end):
    change = end - start
    return {"change_points": round(change, 2), "change_percent": round(change / start * 100, 4),
            "direction": "UP" if change > 0 else "DOWN" if change < 0 else "UNCHANGED"}


class GiftNiftyService:
    def __init__(self, settings, client=None, clock=now_ist):
        self.enabled = settings.gift_enabled
        self.close_time = settings.risk.market_close_time
        self.open_time = settings.risk.market_open_time
        self.client = client if client is not None else UpstoxClient(settings)
        self.clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._cache = None
        self._error = None
        self._reference_day = None
        self._baseline = None

    def set_reference_day(self, day):
        """Caller supplies the prior Indian session date from closed NSE bars."""
        with self._lock:
            if day != self._reference_day:
                self._reference_day = day
                self._baseline = None

    def start(self):
        if self.enabled and self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name="gift-nifty", daemon=True)
            self._thread.start()

    def _run(self):
        try:
            while not self._stop.is_set():
                self.refresh()
                if self._stop.wait(REFRESH_SECONDS):
                    break
        finally:
            self.client.session.close()

    def refresh(self):
        if not self.enabled:
            return
        try:
            raw_quote = self.client.gift_quote()
            quote = quote_value(raw_quote, self.clock())
        except Exception:
            with self._lock:
                self._error = "QUOTE_UNAVAILABLE"
            return
        bars, momentum_error = [], None
        try:
            rows = self.client.gift_candles()
            bars = closed_bars(rows, self.clock())
        except Exception:
            momentum_error = "CANDLES_UNAVAILABLE"
        with self._lock:
            day, baseline = self._reference_day, self._baseline
        baseline_error = None
        if day is not None and baseline is None and day < self.clock().date():
            try:
                historical = closed_bars(self.client.gift_candles(day), self.clock())
                target = datetime.combine(day, self.close_time, IST)
                baseline = next(((end, close) for end, close in historical if end == target), None)
                if baseline is None:
                    baseline_error = "EXACT_PRIOR_CLOSE_BAR_MISSING"
            except Exception:
                baseline_error = "PRIOR_CLOSE_UNAVAILABLE"
        observed = self.clock()
        with self._lock:
            # A midnight/day-roll update must not publish the previous baseline.
            if day != self._reference_day:
                baseline = None
            self._baseline = baseline
            self._cache = dict(quote, fetched_at=observed.isoformat(), bars=bars[-4:],
                               baseline=baseline, reference_day=day.isoformat() if day else None,
                               momentum_error=momentum_error, baseline_error=baseline_error)
            self._error = None

    def snapshot(self, moment, nifty_candles=()):
        with self._lock:
            cache, error, reference_day = self._cache, self._error, self._reference_day
        # Refresh replaces the cache atomically; copy outside the shared lock.
        cache = deepcopy(cache)
        result = {"source": "Upstox GIFT Nifty proxy", "instrument_key": KEY,
                  "status": "DISABLED", "provider_refresh_seconds": PROVIDER_REFRESH_SECONDS,
                  "last_error": error, "momentum": {"status": "UNAVAILABLE"},
                  "since_prior_indian_close": {"status": "UNAVAILABLE"},
                  "nifty_alignment": {"status": "UNAVAILABLE"}}
        if not self.enabled:
            return result
        if error:
            result["status"] = "UNAVAILABLE"
            return result
        if cache is None:
            result["status"] = "PENDING"
            return result
        fetched = datetime.fromisoformat(cache["fetched_at"])
        quote_time = datetime.fromisoformat(cache["quote_time"])
        quote_age = (moment - quote_time).total_seconds()
        fetch_age = (moment - fetched).total_seconds()
        result.update(fetched_at=cache["fetched_at"], quote_time=cache["quote_time"],
                      quote_age_seconds=round(quote_age, 1))
        if min(quote_age, fetch_age) < 0:
            result["status"] = "NOT_YET_OBSERVED"
            return result
        if max(quote_age, fetch_age) > QUOTE_MAX_AGE_SECONDS:
            result["status"] = "STALE"
            return result
        result.update(status="AVAILABLE", price=cache["price"])
        opening_ends = datetime.combine(moment.date(), self.open_time, IST) + OPENING_WINDOW
        if moment >= opening_ends:
            # GIFT Nifty is NIFTY futures on another venue. Once NSE is trading,
            # its move and "agreement" just restate NIFTY a few minutes late,
            # which a reviewer could mistake for independent confirmation.
            result["session_phase"] = "INTRADAY"
            for key in ("momentum", "since_prior_indian_close", "nifty_alignment"):
                result[key] = {"status": "NOT_APPLICABLE", "reason": INTRADAY_REASON}
            return result
        result["session_phase"] = "OPENING"
        baseline = cache["baseline"]
        if (baseline and baseline[0] < quote_time and reference_day is not None
                and reference_day.isoformat() == cache["reference_day"]
                and reference_day < moment.date()):
            result["since_prior_indian_close"] = dict(
                status="AVAILABLE", reference_time=baseline[0].isoformat(), reference_price=baseline[1],
                end_time=quote_time.isoformat(), **movement(baseline[1], cache["price"]))
        else:
            result["since_prior_indian_close"]["reason"] = cache["baseline_error"] or "NO_PRIOR_SESSION_BASELINE"
        bars = cache["bars"]
        if (len(bars) == 4 and 0 <= (moment - bars[-1][0]).total_seconds() <= BAR_MAX_AGE_SECONDS
                and all(bars[i][0] - bars[i-1][0] == timedelta(minutes=5) for i in range(1, 4))):
            first, last = bars[0], bars[-1]
            metric = dict(status="AVAILABLE", start_time=first[0].isoformat(), end_time=last[0].isoformat(),
                          start_price=first[1], end_price=last[1], **movement(first[1], last[1]))
            result["momentum"] = metric
            # Compare like-for-like windows, not the latest mismatched candles.
            nifty = {c.start + timedelta(minutes=c.interval_minutes): c.close for c in nifty_candles
                     if c.closed and c.interval_minutes == 5 and c.start + timedelta(minutes=5) <= moment}
            if first[0] in nifty and last[0] in nifty:
                nmove = movement(positive(nifty[first[0]]), positive(nifty[last[0]]))
                result["nifty_alignment"] = dict(status="AVAILABLE", start_time=metric["start_time"],
                    end_time=metric["end_time"], nifty_change_percent=nmove["change_percent"],
                    nifty_direction=nmove["direction"],
                    relationship="AGREES" if nmove["direction"] == metric["direction"] else "DIVERGES")
        else:
            result["momentum"]["reason"] = cache["momentum_error"] or "INSUFFICIENT_FRESH_CONTIGUOUS_BARS"
        return result

    def close(self, timeout=10.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            return not self._thread.is_alive()
        else:
            self.client.session.close()
            return True
