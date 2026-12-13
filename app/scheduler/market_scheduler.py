"""Alignment to real 5-minute market boundaries.

`sleep(300)` is deliberately not used. It accumulates drift: the loop's own work
is added to every interval, so after an hour the "09:20" cycle might be running
at 09:23. This scheduler instead computes the next absolute boundary from the
clock and waits until then, so a cycle always fires shortly after :00 :05 :10
regardless of how long the previous one took.

A small settle delay is added after each boundary so that in-flight ticks land
in the bar they belong to before it is sealed and analysed.
"""

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from app.config.settings import Settings
from app.market_data.models import SessionState
from app.utils.logging import get_logger
from app.utils.time_utils import next_boundary, now_ist, require_aware

LOGGER = get_logger("scheduler")

# Wait this long after a boundary before sealing and analysing the bar.
SETTLE_SECONDS = 2.0
# Never sleep longer than this in one go, so shutdown stays responsive.
MAX_SLEEP_SECONDS = 30.0


@dataclass
class Tick:
    """One scheduled wake-up."""

    scheduled_for: datetime
    fired_at: datetime
    state: SessionState

    @property
    def lateness_seconds(self) -> float:
        return (self.fired_at - self.scheduled_for).total_seconds()


class MarketScheduler:
    """Yields one tick per interval boundary, aligned to the wall clock."""

    def __init__(self, settings: Settings, stop_event: threading.Event | None = None,
                 sleeper=None, clock=None, stop_file: Path | None = None) -> None:
        self.settings = settings
        self.interval = settings.strategy.analysis_interval_minutes
        self._stop = stop_event if stop_event is not None else threading.Event()
        # Injectable for tests, so no test ever waits on real time.
        self._sleep = sleeper if sleeper is not None else self._default_sleep
        self._clock = clock if clock is not None else now_ist
        # Creating this file asks for a graceful shutdown. Needed because a
        # detached process on Windows cannot be sent Ctrl+C, and a hard kill
        # would skip the end-of-day close and the daily report.
        self.stop_file = stop_file
        self.state = SessionState.STARTING
        self.ticks_fired = 0
        self.missed_boundaries = 0
        self.on_idle = None

    def _default_sleep(self, seconds: float) -> bool:
        """Sleep, returning True if a stop was requested during the wait."""
        if self.on_idle is not None:
            try:
                self.on_idle()
            except Exception:
                LOGGER.exception("Position/health monitor failed")
            seconds = min(seconds, 1.0)
        if self._stop.wait(seconds):
            return True
        return self._stop_file_present()

    def _stop_file_present(self) -> bool:
        if self.stop_file is None:
            return False
        try:
            if self.stop_file.exists():
                LOGGER.info("Stop file %s found; shutting down cleanly",
                            self.stop_file)
                self._stop.set()
                return True
        except OSError:
            # An unreadable path must not stop the session.
            return False
        return False

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set() or self._stop_file_present()

    def next_run_at(self, reference: datetime | None = None) -> datetime:
        """The instant the next cycle should fire: boundary plus settle delay."""
        moment = require_aware(reference) if reference is not None else self._clock()
        return next_boundary(moment, self.interval) + timedelta(seconds=SETTLE_SECONDS)

    def wait_for_next(self, reference: datetime | None = None) -> datetime | None:
        """Block until the next boundary. Returns the target, or None if stopped.

        The wait is recomputed against the clock on every loop, so a long cycle
        or a suspended process cannot cause the schedule to drift.
        """
        target = self.next_run_at(reference)
        while not self.stopping:
            remaining = (target - self._clock()).total_seconds()
            if remaining <= 0:
                return target
            if self._sleep(min(remaining, MAX_SLEEP_SECONDS)):
                return None
        return None

    def run(self, calendar, on_tick, on_state_change=None,
            max_ticks: int | None = None) -> None:
        """Drive the analysis loop until stopped or the session ends.

        `calendar` supplies session state; `on_tick` receives each `Tick`.
        Exceptions from `on_tick` are logged and the loop continues: one bad
        cycle must not end the session.
        """
        self._set_state(SessionState.STARTING, on_state_change)
        fired = 0

        while not self.stopping:
            if max_ticks is not None and fired >= max_ticks:
                break

            moment = self._clock()
            state = calendar.state(moment)

            if state is SessionState.WAITING_FOR_MARKET:
                self._set_state(state, on_state_change)
                opens_at = calendar.next_open(moment)
                if opens_at is None:
                    LOGGER.info("No upcoming session found; stopping")
                    break
                remaining = (opens_at - moment).total_seconds()
                LOGGER.info("Waiting %s for the market to open at %s",
                            _duration(remaining), f"{opens_at:%H:%M}")
                if self._sleep(min(max(remaining, 1.0), MAX_SLEEP_SECONDS)):
                    break
                continue

            if state is SessionState.MARKET_CLOSED:
                self._set_state(state, on_state_change)
                LOGGER.info("Market is closed; analysis loop ending")
                break

            self._set_state(SessionState.MARKET_OPEN, on_state_change)
            target = self.wait_for_next(moment)
            if target is None:
                break

            fired_at = self._clock()
            lateness = (fired_at - target).total_seconds()
            if lateness > self.interval * 60:
                # The process was suspended or a cycle overran badly.
                self.missed_boundaries += 1
                LOGGER.warning("Boundary missed by %s; continuing from the current one",
                               _duration(lateness))

            tick = Tick(scheduled_for=target, fired_at=fired_at,
                        state=SessionState.MARKET_OPEN)
            self.ticks_fired += 1
            fired += 1
            try:
                on_tick(tick)
            except Exception:
                LOGGER.exception("Analysis cycle raised; continuing with the next one")

        self._set_state(SessionState.SHUTTING_DOWN, on_state_change)

    def _set_state(self, state: SessionState, callback) -> None:
        if state is self.state:
            return
        LOGGER.info("Session state: %s", state)
        self.state = state
        if callback is not None:
            try:
                callback(state)
            except Exception:
                LOGGER.exception("Session state callback raised")


def _duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"
