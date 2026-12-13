"""Trading calendar and session state.

A weekday is not automatically a trading day. Holidays come from
`GET /v2/market/holidays`, session times from `GET /v2/market/timings/{date}`,
and both are cached for the day. If the broker cannot verify the session,
entries are blocked. Configured holidays can add closures, never force an open.

All comparisons are in Asia/Kolkata.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime

from app.broker.upstox import BrokerError, UpstoxClient
from app.config.settings import Settings
from app.market_data.models import SessionState
from app.utils.logging import get_logger
from app.utils.time_utils import combine, from_epoch_millis, now_ist, require_aware

LOGGER = get_logger("session")

# NSE equity and F&O segment keys as they appear in the timings response.
_SEGMENTS = ("NSE", "NFO")


@dataclass
class SessionWindow:
    day: date
    open_at: datetime
    close_at: datetime
    is_trading_day: bool
    source: str
    description: str = ""

    def contains(self, moment: datetime) -> bool:
        return self.open_at <= require_aware(moment) < self.close_at


@dataclass
class MarketCalendar:
    """Holiday and timing lookup with a one-day cache."""

    settings: Settings
    client: UpstoxClient | None = None
    _holidays: dict[str, str] = field(default_factory=dict)
    _windows: dict[date, SessionWindow] = field(default_factory=dict)
    _holidays_loaded: bool = False
    last_error: str = ""

    def load_holidays(self) -> bool:
        """Fetch the holiday list once. Returns False when unavailable."""
        if self._holidays_loaded:
            return True
        if self.client is None:
            return False
        try:
            rows = self.client.market_holidays()
        except BrokerError as error:
            self.last_error = str(error)
            LOGGER.warning("Could not load market holidays: %s", error)
            return False

        for row in rows:
            day = str(row.get("date") or "")
            kind = str(row.get("holiday_type") or "")
            if not day:
                continue
            closed = row.get("closed_exchanges")
            closed_list = [str(item) for item in closed] if isinstance(closed, list) else []
            # A settlement holiday still has trading; only a full closure counts.
            # A TRADING_HOLIDAY label can still list NSE/NFO as open
            # (special sessions). Use segment closure, not the global label.
            if any(segment in closed_list for segment in _SEGMENTS):
                self._holidays[day] = str(row.get("description") or kind)
        self._holidays_loaded = True
        LOGGER.info("Loaded %d trading holidays", len(self._holidays))
        return True

    def _fallback_window(self, day: date, reason: str) -> SessionWindow:
        risk = self.settings.risk
        weekend = day.weekday() >= 5
        return SessionWindow(
            day=day,
            open_at=combine(day, risk.market_open_time),
            close_at=combine(day, risk.market_close_time),
            is_trading_day=False,
            source=f"configured times ({reason})",
            description="weekend" if weekend else "calendar unavailable; entries blocked",
        )

    def window(self, day: date | None = None) -> SessionWindow:
        """The session window for `day`, from the broker where possible."""
        target = day if day is not None else now_ist().date()
        cached = self._windows.get(target)
        if cached is not None:
            return cached

        if target.isoformat() in self.settings.risk.exchange_holidays:
            window = self._fallback_window(target, "configured holiday")
            window.description = "configured exchange holiday"
            self._windows[target] = window
            return window
        self.load_holidays()
        holiday = self._holidays.get(target.isoformat())
        if holiday is not None:
            window = SessionWindow(
                day=target,
                open_at=combine(target, self.settings.risk.market_open_time),
                close_at=combine(target, self.settings.risk.market_close_time),
                is_trading_day=False, source="broker holiday list",
                description=holiday)
            self._windows[target] = window
            return window

        if self.client is not None:
            try:
                rows = self.client.market_timings(target)
            except BrokerError as error:
                self.last_error = str(error)
                LOGGER.warning("Could not load market timings: %s", error)
                rows = None
            if rows is not None:
                window = self._window_from_timings(target, rows)
                if window is not None:
                    self._windows[target] = window
                    return window
                # An empty timings list means the exchange is shut that day.
                window = SessionWindow(
                    day=target,
                    open_at=combine(target, self.settings.risk.market_open_time),
                    close_at=combine(target, self.settings.risk.market_close_time),
                    is_trading_day=False, source="broker timings (empty)",
                    description="no exchange timings published for this date")
                self._windows[target] = window
                return window

        window = self._fallback_window(target, "broker calendar unavailable")
        self._windows[target] = window
        return window

    def _window_from_timings(self, day: date,
                             rows: list[dict[str, object]]) -> SessionWindow | None:
        for row in rows:
            if str(row.get("exchange") or "").upper() not in _SEGMENTS:
                continue
            start, end = row.get("start_time"), row.get("end_time")
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
                continue
            open_at, close_at = from_epoch_millis(start), from_epoch_millis(end)
            if open_at >= close_at or open_at.date() != day:
                continue
            return SessionWindow(day=day, open_at=open_at, close_at=close_at,
                                 is_trading_day=True, source="broker timings")
        return None

    def is_trading_day(self, day: date | None = None) -> bool:
        return self.window(day).is_trading_day

    def is_open(self, moment: datetime | None = None) -> bool:
        point = require_aware(moment if moment is not None else now_ist())
        window = self.window(point.date())
        return window.is_trading_day and window.contains(point)

    def state(self, moment: datetime | None = None) -> SessionState:
        point = require_aware(moment if moment is not None else now_ist())
        window = self.window(point.date())
        if not window.is_trading_day:
            return SessionState.MARKET_CLOSED
        if point < window.open_at:
            return SessionState.WAITING_FOR_MARKET
        if point >= window.close_at:
            return SessionState.MARKET_CLOSED
        return SessionState.MARKET_OPEN

    def next_open(self, moment: datetime | None = None, horizon_days: int = 10) -> datetime | None:
        """When the market next opens, searching forward a bounded number of days."""
        point = require_aware(moment if moment is not None else now_ist())
        for offset in range(horizon_days + 1):
            day = date.fromordinal(point.date().toordinal() + offset)
            window = self.window(day)
            if not window.is_trading_day:
                continue
            if window.open_at > point:
                return window.open_at
            if window.contains(point):
                return point
        return None

    def describe(self, day: date | None = None) -> str:
        window = self.window(day)
        if not window.is_trading_day:
            detail = f" ({window.description})" if window.description else ""
            return f"{window.day.isoformat()} is not a trading day{detail}"
        return (f"{window.day.isoformat()} trades "
                f"{window.open_at:%H:%M}-{window.close_at:%H:%M} IST "
                f"via {window.source}")
