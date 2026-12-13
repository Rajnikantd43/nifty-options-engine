"""Health and freshness monitoring.

Every dataset has an explicit freshness budget, and a decision is never made
from data older than its budget. `HealthMonitor.report()` collects those checks
into a single `HealthReport` whose `blocking_reasons` tuple is the hard gate the
signal engine consults: if it is non-empty, no new signal may be generated.

Staleness is treated as a distinct failure from disconnection, because a
connected socket that has stopped delivering ticks is the more dangerous case —
it looks healthy while the prices go quietly out of date.
"""

from datetime import datetime

from app.config.settings import Settings
from app.market_data.models import (
    Candle, FeedState, HealthReport, SystemHealth,
)
from app.utils.logging import get_logger
from app.utils.time_utils import age_seconds, candle_close_time, now_ist

LOGGER = get_logger("health")

# Freshness labels, used in blocking reasons so a log line names the dataset.
NIFTY_STALE = "NIFTY_STALE"
OPTION_CHAIN_STALE = "OPTION_CHAIN_STALE"
VIX_STALE = "VIX_STALE"
FUTURE_TOLERANCE_SECONDS = 5.0


class HealthMonitor:
    """Tracks feed, data freshness, storage and integrations."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.disk_writable = True
        self.alerts_healthy = True
        self.ai_available = False
        self.last_option_chain_error = ""
        self.consecutive_chain_failures = 0

    def report(
        self,
        feed_state: FeedState,
        underlying_updated_at: datetime | None,
        option_chain_updated_at: datetime | None,
        vix_updated_at: datetime | None,
        last_closed_candle: Candle | None,
        indicators_ready: bool,
        market_open: bool,
        reference: datetime | None = None,
        candle_quality_reasons: tuple[str, ...] = (),
    ) -> HealthReport:
        """Build the report and decide whether signalling is permitted."""
        moment = reference if reference is not None else now_ist()
        feed = self.settings.feed
        blocking: list[str] = []
        if not market_open:
            blocking.append("market is closed or session is unverified")

        underlying_age = age_seconds(underlying_updated_at, moment)
        chain_age = age_seconds(option_chain_updated_at, moment)
        vix_age = age_seconds(vix_updated_at, moment)
        # The cycle's reference time is taken before inputs are assembled, while the
        # feed thread keeps updating and the chain may refresh. Data stamped up to
        # FUTURE_TOLERANCE_SECONDS after the reference arrived DURING the cycle; it
        # is fresh, not future (2 cycles were discarded this way on 2026-10-12 with
        # the PC clock within 0.01 s of time.windows.com). Anything further ahead is
        # still a clock/data fault and blocks signals.
        if underlying_age < -FUTURE_TOLERANCE_SECONDS or chain_age < -FUTURE_TOLERANCE_SECONDS:
            blocking.append("market data timestamp is in the future")
        elif min(underlying_age, chain_age) < 0:
            # Never silent (Codex review 2026-10-12): every use of the tolerance is logged
            # with its size, so a drifting clock shows up as a growing number here.
            LOGGER.info("Data arrived during the cycle: tick %.2fs, chain %.2fs after the reference "
                        "(tolerance %.0fs); candles still close by the reference time",
                        max(-underlying_age, 0.0), max(-chain_age, 0.0), FUTURE_TOLERANCE_SECONDS)
        underlying_age, chain_age = max(underlying_age, 0.0), max(chain_age, 0.0)

        # Feed state. Only enforced while the market is open: outside hours a
        # disconnected feed is expected, not a fault.
        if market_open:
            if feed_state is FeedState.DISCONNECTED:
                blocking.append("market data feed is DISCONNECTED")
            elif feed_state is FeedState.RECONNECTING:
                blocking.append("market data feed is RECONNECTING")
            elif feed_state is FeedState.STALE:
                blocking.append("market data feed is STALE")

            if underlying_age > feed.stale_seconds:
                blocking.append(
                    f"{NIFTY_STALE}: last underlying tick was "
                    f"{_age_text(underlying_age)} ago, budget "
                    f"{feed.stale_seconds:.0f}s")

            if chain_age > feed.option_chain_stale_seconds:
                blocking.append(
                    f"{OPTION_CHAIN_STALE}: last option chain read was "
                    f"{_age_text(chain_age)} ago, budget "
                    f"{feed.option_chain_stale_seconds:.0f}s")

        if not indicators_ready:
            blocking.append("indicators are not ready")

        if last_closed_candle is None:
            blocking.append("no closed analysis candle yet")
        else:
            end = candle_close_time(last_closed_candle.start, last_closed_candle.interval_minutes)
            bar_age = age_seconds(end, moment)
            if not last_closed_candle.closed or bar_age < 0:
                blocking.append("analysis candle has not closed")
            elif bar_age >= last_closed_candle.interval_minutes * 60:
                blocking.append("last closed analysis candle is stale")
        # 11 Nov 2026 (P0): an incomplete, unverified or inconsistent decision candle
        # blocks new signals (app/market_data/candle_quality.py). Exits do not read this.
        if market_open:
            blocking.extend(candle_quality_reasons)

        if not self.disk_writable:
            blocking.append("data directory is not writable")
        if self.settings.ai.required and not self.ai_available:
            blocking.append("required AI review is unavailable")
        if self.settings.alerts.require_remote and not self.alerts_healthy:
            blocking.append("required remote alert delivery is unavailable")

        # VIX staleness degrades the report but does not block: the system is
        # designed to work with volatility classified from ATR when VIX is
        # unavailable, and blocking on it would stop trading for a secondary input.
        degraded: list[str] = []
        if market_open and vix_age > feed.vix_stale_seconds:
            degraded.append(f"{VIX_STALE}: last India VIX tick was "
                            f"{_age_text(vix_age)} ago")
        if not self.alerts_healthy:
            degraded.append("no remote alert channel is healthy")

        if blocking:
            status = SystemHealth.UNHEALTHY
        elif degraded:
            status = SystemHealth.DEGRADED
        else:
            status = SystemHealth.HEALTHY

        if blocking:
            LOGGER.debug("Signals blocked: %s", "; ".join(blocking))

        return HealthReport(
            status=status,
            feed_state=feed_state,
            underlying_age_seconds=underlying_age,
            option_chain_age_seconds=chain_age,
            vix_age_seconds=vix_age,
            last_closed_candle=last_closed_candle.start if last_closed_candle else None,
            indicators_ready=indicators_ready,
            ai_available=self.ai_available,
            alerts_healthy=self.alerts_healthy,
            disk_writable=self.disk_writable,
            blocking_reasons=tuple(blocking),
        )

    def record_chain_failure(self, error: str) -> None:
        self.consecutive_chain_failures += 1
        self.last_option_chain_error = error

    def record_chain_success(self) -> None:
        self.consecutive_chain_failures = 0
        self.last_option_chain_error = ""

    def summary(self, report: HealthReport) -> str:
        """One line for the console."""
        parts = [f"health {report.status}", f"feed {report.feed_state}"]
        if report.underlying_age_seconds != float("inf"):
            parts.append(f"tick {_age_text(report.underlying_age_seconds)}")
        if report.option_chain_age_seconds != float("inf"):
            parts.append(f"chain {_age_text(report.option_chain_age_seconds)}")
        if not report.may_signal:
            parts.append(f"BLOCKED ({report.blocking_reasons[0]})")
        return " | ".join(parts)


def _age_text(seconds: float) -> str:
    if seconds == float("inf"):
        return "never"
    if seconds < 90:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.1f}m"
