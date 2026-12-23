"""Wires the components together for live paper analysis and dry-run checks.

This is the only place that touches the network in anger. It owns startup
validation, the feed thread, warm-up, the scheduler loop, the option-chain
refresh budget, restart recovery, end-of-day close and the daily report.

ENABLE_LIVE_TRADING stays False. With PAPER_MODE=false (owner decision 7 Nov
2026) `app.live.executor` mirrors paper entries and exits as real Upstox
orders; with PAPER_MODE=true (the default) no order client exists. Paper
alerts still say PAPER TRADE; real-order emails are headed "LIVE:".
"""

import signal as signal_module
import sys
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as dtime, timedelta
from typing import Callable

from app.alerts import formatter
from app.alerts.manager import AlertManager, AlertState
from app.analysis import ai_analyzer
from app.broker.upstox import BrokerAuthError, BrokerError, UpstoxClient
from app.broker.websocket_feed import MarketFeed
from app.config.settings import Settings
from app.engine.analysis_engine import AnalysisEngine, CycleInputs
from app.market_data.data_health import HealthMonitor
from app.market_data.historical_loader import HistoricalLoader
from app.market_data.market_state import MarketState
from app.market_data.models import (
    Candle, Decision, FeedState, SessionState, SystemHealth,
)
from app.market_data.session import MarketCalendar
from app.options.contracts import ContractRegistry
from app.options import premium_checks
from app.options.option_chain import OptionChainService
from app.reports import blocked_review, daily_report
from app.risk.risk_engine import DayState, RiskEngine
from app.scheduler.market_scheduler import MarketScheduler, Tick
from app.storage.csv_store import CsvStore
from app.storage.journal import Journal, already_analysed, recover
from app.utils.logging import get_logger
from app.utils.time_utils import IST, age_seconds, now_ist, trading_date
from app.utils.session_lock import SessionLock
from app.utils.runtime_status import CallBudget, HeartbeatWriter, keep_awake, write_status

LOGGER = get_logger("runner")


#

# Every check the banner reports, in display order. Declared so that an early
# failure still produces a complete banner rather than a truncated one.
CHECK_NAMES = (
    "Upstox Authentication", "NIFTY Instrument", "India VIX", "Option Contracts",
    "Option Chain", "Market Calendar", "CSV Storage", "Alert Channel",
    "AI Analyzer", "Live Trading", "Market Feed",
)


@dataclass
class StartupReport:
    """Result of pre-flight validation."""

    checks: list[tuple[str, str]] = field(default_factory=list)
    fatal: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, name: str, status: str) -> None:
        self.checks.append((name, status))

    def fill_unchecked(self, status: str = "NOT CHECKED") -> None:
        """Mark every check that never ran, so the banner stays complete."""
        done = {name for name, _ in self.checks}
        for name in CHECK_NAMES:
            if name not in done:
                self.checks.append((name, status))

    @property
    def ok(self) -> bool:
        return not self.fatal

    def render(self, mode: str) -> str:
        ordered = sorted(
            self.checks,
            key=lambda item: CHECK_NAMES.index(item[0])
            if item[0] in CHECK_NAMES else len(CHECK_NAMES))
        return formatter.startup_banner(ordered, mode)


class Runner:
    """Owns the live paper-analysis session."""

    def __init__(self, settings: Settings, client: UpstoxClient | None = None) -> None:
        self.settings = settings
        self.client = client if client is not None else UpstoxClient(settings)
        self.state = MarketState(settings)
        self.monitor = HealthMonitor(settings)
        self.calendar = MarketCalendar(settings, self.client)
        self.registry = ContractRegistry(settings, self.client)
        self.chain_service = OptionChainService(settings, self.client)
        self.loader = HistoricalLoader(settings, self.client)
        from app.market_data.news import NewsService
        self.news = NewsService(settings)
        from app.market_data.gift_nifty import GiftNiftyService
        self.gift = GiftNiftyService(settings)
        from app.analysis.shadow_agents import ShadowMaster
        self.shadow_agents = ShadowMaster(settings)
        self.orderflow = None               # F3 order-flow recorder, built in start_feed()
        # Market Evidence Layer v1 (shadow): built on the first cycle; never read by the engine.
        self.market_evidence = None
        self.market_evidence_reason = None
        from app.strategies.s3_gap_fill import S3ForwardTracker
        # self.alerts is created below; resolve it when an email is actually sent.
        self.s3_forward = S3ForwardTracker(
            settings, notify=lambda subject, body: self.alerts.notify(subject, body))
        # Paired research hypothesis (docs/STRATEGY_LAB.md): one changed input,
        # silent, never a replacement for S3.
        self.s3_ltp_forward = S3ForwardTracker(settings, variant="S3-LTP")

        self.day: date = trading_date()
        self.store = CsvStore(settings, self.day)
        self.journal = Journal(settings, self.store, self.day)
        self.alerts = AlertManager(settings)
        self.shadow_agents.alert_callback = self._notify_shadow_agent_alert
        self.risk = RiskEngine(settings, DayState(day=self.day))
        self.analyzer = ai_analyzer.build(settings)
        self.engine = AnalysisEngine(
            settings=settings, risk_engine=self.risk, alerts=self.alerts,
            journal=self.journal, analyzer=self.analyzer, registry=self.registry)
        from app.live import executor as live_executor
        self.live = live_executor.build(
            settings, lambda subject, body: self.alerts.notify(subject, body), self.day)
        self.engine.live = self.live

        self.feed: MarketFeed | None = None
        self.vix_daily_closes: list[float] = []
        self.live_since: datetime | None = None
        self.stop_event = threading.Event()
        self.stop_file = settings.storage.data_path() / "STOP"
        self.lock_file = settings.storage.data_path() / "RUNNING.pid"
        self.session_lock = SessionLock(settings.storage.data_path() / "RUNNING.lock")
        self.scheduler = MarketScheduler(settings, self.stop_event,
                                         stop_file=self.stop_file)
        self.scheduler.on_idle = self.on_idle
        self._last_heartbeat = None
        self._heartbeat_writer = None
        self.indicators_ready = False
        self.last_chain_fetch: datetime | None = None
        self.warmup_summary = ""
        self.recovered_notes: tuple[str, ...] = ()
        self.last_analyzed_candle: datetime | None = None

    # ----------------------------------------------------------------- startup

    def validate(self, connect_feed: bool = True) -> StartupReport:
        """Pre-flight checks. Mandatory failures are reported, never ignored."""
        report = StartupReport()

        # 1. Authentication.
        try:
            self.client.check_connection()
            report.add("Upstox Authentication", "OK")
        except BrokerError as error:
            # Nothing else can be verified without a working token, so the
            # remaining checks are reported as not attempted rather than passed.
            report.add("Upstox Authentication", "FAILED")
            report.add("Live Trading", "DISABLED")
            report.fatal.append(f"Authentication: {error}")
            report.fill_unchecked()
            return report

        # 2. Underlying instrument reachable.
        try:
            candles = self.loader.load_intraday(
                self.settings.instruments.underlying_key, "minutes",
                self.settings.strategy.analysis_interval_minutes)
            report.add("NIFTY Instrument", "OK" if candles is not None else "NO DATA")
        except BrokerError as error:
            report.add("NIFTY Instrument", "FAILED")
            report.fatal.append(f"NIFTY market data: {error}")

        # 3. India VIX is useful but not mandatory.
        try:
            self.loader.load_intraday(self.settings.instruments.vix_key, "minutes",
                                      self.settings.strategy.analysis_interval_minutes)
            report.add("India VIX", "OK")
        except BrokerError:
            report.add("India VIX", "UNAVAILABLE")
            report.warnings.append("India VIX unavailable; volatility will be "
                                   "classified from ATR instead")

        # 4. Option contracts and expiry discovery.
        try:
            expiry = self.registry.refresh(self.day)
            self.state.set_expiry(expiry)
            # Size against the broker's lot size, not the configured fallback.
            self.risk.lot_size_override = self.registry.lot_size
            if self.registry.lot_size != self.settings.risk.lot_size:
                report.warnings.append(
                    f"broker reports a lot size of {self.registry.lot_size}, not the "
                    f"configured {self.settings.risk.lot_size}; sizing uses "
                    f"{self.registry.lot_size}")
            report.add("Option Contracts",
                       f"OK (expiry {expiry}, lot {self.registry.lot_size})")
        except BrokerError as error:
            report.add("Option Contracts", "FAILED")
            report.fatal.append(f"Option contracts: {error}")

        # 5. Option chain.
        if self.registry.expiry:
            try:
                chain = self.chain_service.fetch(self.registry.expiry)
                if chain.strikes:
                    self.state.set_option_chain(chain)
                    self.last_chain_fetch = chain.fetched_at
                    report.add("Option Chain", f"OK ({len(chain.strikes)} strikes)")
                else:
                    report.add("Option Chain", "EMPTY")
                    report.fatal.append("Option chain returned no strikes")
            except BrokerError as error:
                report.add("Option Chain", "FAILED")
                report.fatal.append(f"Option chain: {error}")

        # 6. Trading calendar.
        window = self.calendar.window(self.day)
        report.add("Market Calendar",
                   "OK" if window.is_trading_day else f"CLOSED ({window.description or 'not a trading day'})")
        if "unavailable" in window.source:
            report.fatal.append("Exchange calendar unavailable; session cannot be verified")

        # 7. Storage.
        if self.journal.prepare() and self.store.writable():
            self.monitor.disk_writable = True
            report.add("CSV Storage", f"OK ({self.store.root})")
        else:
            self.monitor.disk_writable = False
            report.add("CSV Storage", "FAILED")
            report.fatal.append(f"Cannot write to {self.store.root}")

        # 8. Alert channels.
        statuses = self.alerts.channel_status()
        self.monitor.alerts_healthy = self.alerts.healthy()
        report.add("Alert Channel",
                   ", ".join(f"{name}={status}" for name, status in statuses))
        if not any(status == "OK" for _, status in statuses):
            report.fatal.append("No alert channel is available")
        remote = [name for name, status in statuses
                  if name != "console" and status == "OK"]
        if not remote:
            report.warnings.append("No remote alert channel is configured; alerts "
                                   "will appear on the console only")

        # 9. AI layer.
        self.monitor.ai_available = self.analyzer.available()
        report.add("AI Analyzer", "OK" if self.monitor.ai_available else "DISABLED")

        # 10. Real orders only with PAPER_MODE=false; reconciled with the broker first.
        # PAPER_MODE=true runs the same mirror as a DRY RUN (read-only broker checks,
        # simulated orders, nothing sent).
        if getattr(self, "live", None) is None:
            report.add("Live Trading", "DISABLED")
        elif not connect_feed:
            # Validation only: never reconcile or latch the day's record outside a session.
            report.add("Live Trading", ("DRY RUN" if self.live.dry else "LIVE ORDERS")
                       + " (broker checks run at session start)")
        elif not self._take_session_lock():
            # 8 Nov: the running session owns the day's live record; a second process
            # must not reconcile, cancel or close its orders. Taken (and kept) here,
            # before reconciliation, so two launches cannot both pass; run() reuses it.
            report.add("Live Trading", "NOT STARTED")
            report.fatal.append("Another engine session is running; it owns the live order record")
        else:
            self.live.premium_source = self._live_premium
            self.live.quote_source = self._live_quote
            notes = self.live.start()
            if self.live.worker is None:
                self.live.start_worker()
            halted = self.live.book.halted
            label = "DRY RUN (PAPER_MODE=true, no orders sent)" if self.live.dry else "LIVE ORDERS"
            report.add("Live Trading", f"{label}{' - NEW ENTRIES HALTED' if halted else ''}")
            if not self.live.dry:
                report.warnings.append("PAPER_MODE=false: paper entries and exits are sent as REAL orders")
            prefix = "dry run" if self.live.dry else "live"
            report.warnings.extend(f"{prefix}: {note}" for note in notes)
            if halted:
                report.warnings.append(f"{prefix} entries halted: {halted}")

        # 11. Feed.
        if connect_feed:
            report.add("Market Feed", "CONNECTING")
        else:
            report.add("Market Feed", "NOT STARTED (dry run)")

        return report

    # -------------------------------------------------------------- warm-up

    def warm_up(self) -> bool:
        """Load history and mark indicators ready. No signals before this passes."""
        result = self.loader.warm_up()
        self.state.seed_candles(result.minute_candles, result.analysis_candles)
        # Save warm-up and every closed bar, including bars sealed by ticks.
        self.journal.write_candles(self.state.closed_candles_1m(), 1)
        self.journal.write_candles(self.state.closed_candles(), self.settings.strategy.analysis_interval_minutes)
        self.indicators_ready = result.ready
        self.warmup_summary = result.summary
        # Bars that start after this instant are fully observed by the live feed.
        self.live_since = now_ist()
        # Daily India VIX history for IV rank. Prior sessions only, so one
        # load serves the whole day.
        self.vix_daily_closes = self.loader.load_vix_daily_closes()
        LOGGER.info("Loaded %d daily India VIX closes for IV rank",
                    len(self.vix_daily_closes))
        if self.engine.position is not None:
            inputs = self.build_inputs(now_ist())
            if inputs is not None:
                self.engine.last_snapshot = self.engine.build_snapshot(inputs)
        self.journal.write_event(
            "INFO" if result.ready else "WARNING", "warmup",
            "indicators ready" if result.ready else "indicators not ready",
            result.summary)
        LOGGER.info("INDICATORS_READY=%s (%s)", str(result.ready).lower(), result.summary)
        return result.ready

    def recover_state(self) -> None:
        """Rebuild today's state so a restart does not re-alert or reset limits."""
        if isinstance(self.analyzer, ai_analyzer.LLMAnalyzer):
            try:
                budget = CallBudget(self.store.root / "ai_usage.json")
                self.analyzer._calls_today = budget.count
                self.analyzer.before_call = budget.reserve
            except (OSError, ValueError, KeyError):
                raise BrokerError("Persisted AI usage is unreadable; session blocked") from None
        state = recover(self.settings, self.store,
                        live_unfilled=getattr(getattr(self, "live", None), "live_unfilled", None))
        self.recovered_notes = state.notes
        if state.alert_state is not None:
            self.alerts.state = state.alert_state
        if state.day_state is not None:
            state.day_state.day = self.day
            self.risk.state = state.day_state
        self._recovered = state
        if state.recovery_error:
            raise BrokerError(state.recovery_error)
        if state.open_position is not None:
            self.engine.restore_position(state.open_position)
        self.last_analyzed_candle = state.last_candle_start
        if state.recovered:
            self.journal.write_event("INFO", "recovery", "state restored",
                                     "; ".join(state.notes))

    # ------------------------------------------------------------------- feed

    def start_feed(self) -> bool:
        """Start the V3 feed and subscribe to the underlying, VIX and options."""
        # F3 research (owner-approved 2026-10-12): record NIFTY front-month futures
        # ticks with 5-level depth for order-flow study. Never feeds the engine.
        from app.market_data import orderflow_recorder
        self.orderflow, reason = orderflow_recorder.build(self.settings, now_ist())
        if self.orderflow is None:
            LOGGER.info("Order-flow recording off: %s", reason)
        feed = MarketFeed(self.settings, self.client,
                          on_tick=self._on_tick, on_status=self.state.on_segment_status,
                          on_frame=self.orderflow.on_frame if self.orderflow else None)
        self.feed = feed
        subscriptions = {
            self.settings.instruments.underlying_key: self.settings.feed.mode,
            self.settings.instruments.vix_key: self.settings.feed.mode,
        }
        if self.orderflow is not None:
            subscriptions[self.orderflow.instrument_key] = "full"   # full = 5-level depth
        feed.start(subscriptions)
        connected = feed.wait_until_connected(20.0)
        if connected:
            self._subscribe_options()
        else:
            LOGGER.warning("Market feed did not connect within 20s; it will keep retrying")
        return connected

    def _subscribe_options(self) -> None:
        spot = self.state.spot
        if spot is None or self.feed is None:
            return
        keys = self.registry.keys_for_window(spot)
        if self.engine.position is not None and self.engine.position.is_open:
            keys = list(keys) + [self.engine.position.contract.instrument_key]
        # A real position can outlive its paper position (an exit still being retried): its quote
        # prices the exit and the day limits, so it stays subscribed until it is closed.
        trade = self.live.open_trade() if getattr(self, "live", None) is not None else None
        if trade is not None and trade.instrument not in keys:
            keys = list(keys) + [trade.instrument]
        wanted = set(keys)
        protected = {self.settings.instruments.underlying_key, self.settings.instruments.vix_key}
        if getattr(self, "orderflow", None) is not None:
            protected.add(self.orderflow.instrument_key)
        obsolete = set(self.feed.subscriptions()) - wanted - protected
        self.feed.unsubscribe(obsolete)
        if keys:
            # option_greeks mode carries LTP, first-level depth, OI, IV and Greeks,
            # which is everything the position monitor needs, at lower volume than
            # full depth.
            self.feed.subscribe(keys, "full")

    def _on_tick(self, tick) -> None:
        """Feed-thread callback. Cheap: no analysis happens here."""
        recorder = getattr(self, "orderflow", None)
        if recorder is not None and tick.instrument_key == recorder.instrument_key:
            return          # research-only instrument: never enters market state
        self.state.on_tick(tick)

    def monitor_position(self) -> None:
        """Existing hard stops from fresh quotes; independent worker in live mode.

        P0 2026-10-22 (PR08): `_risk_evaluated` is True only when the existing
        stop/target rules actually ran on a fresh, valid underlying quote (or
        there is no position to monitor). Missing restored context, an unknown
        contract or invalid quotes leave it False and set a degraded reason.
        Exit formulas are unchanged."""
        position = self.engine.position
        self._risk_data_reason = "OK"
        self._risk_evaluated = False
        if position is None or not position.is_open:
            self._risk_evaluated = True
            return
        moment = now_ist()
        if getattr(self, "live_safety", None) and (not self.feed or self.feed.state is not FeedState.CONNECTED):
            self._risk_data_reason = "FEED_UNAVAILABLE_POSITION_PRESERVED"
            if self.risk.must_exit_now(moment) and self.engine.last_snapshot is not None:
                from dataclasses import replace
                self.engine.force_close(replace(self.engine.last_snapshot, timestamp=moment), premium_override=None)
            return
        if self.engine.last_snapshot is None:
            # A restored position before the first snapshot: stops cannot run yet.
            self._risk_data_reason = "POSITION_CONTEXT_MISSING_STOPS_NOT_EVALUATED"
            return
        underlying = self.state.latest_tick(self.settings.instruments.underlying_key, timeout=.02)
        option = self.state.latest_tick(position.contract.instrument_key, timeout=.02)
        if (underlying is None or not _valid_price(underlying.last_price)
                or not 0 <= age_seconds(underlying.timestamp, moment) <= self.settings.feed.stale_seconds):
            self._risk_data_reason = "UNDERLYING_STALE_POSITION_PRESERVED"
            # Mandatory exit still runs; do not treat an old quote as a fresh fill.
            if self.risk.must_exit_now(moment) and self.engine.last_snapshot is not None:
                from dataclasses import replace
                snapshot = replace(self.engine.last_snapshot, timestamp=moment)
                self.engine.monitor_price(moment, snapshot.spot, None)
            return
        contract_ok = (bool(position.contract.instrument_key)
                       and str(position.contract.expiry or "9999")[:10] >= moment.date().isoformat()
                       and (option is None or option.instrument_key == position.contract.instrument_key))
        premium = None
        if contract_ok and option is not None and 0 <= age_seconds(option.timestamp, moment) <= self.settings.feed.stale_seconds:
            premium = option.bid_price if option.bid_price and option.bid_price > 0 else option.last_price
            if not _valid_price(premium):
                premium = None
        if not contract_ok:
            self._risk_data_reason = "CONTRACT_IDENTITY_UNVERIFIED"
        elif premium is None:
            self._risk_data_reason = "OPTION_STALE_NO_EXIT_VALUATION"
        before = self.engine.stop_evaluations
        result = self.engine.monitor_price(moment, underlying.last_price, premium)
        self._risk_evaluated = self.engine.stop_evaluations > before
        if result is not None:
            if not getattr(self, "live_safety", None):
                self._log_cycle(result)

    def _live_premium(self, instrument: str) -> float | None:
        """Fresh bid (else last price) of a real position, for the day limits."""
        moment = now_ist()
        tick = self.state.latest_tick(instrument, timeout=.02)
        if tick is None or not 0 <= age_seconds(tick.timestamp, moment) <= self.settings.feed.stale_seconds:
            return None
        price = tick.bid_price if tick.bid_price and tick.bid_price > 0 else tick.last_price
        return price if _valid_price(price) else None

    def _live_quote(self, instrument: str, side: str) -> float | None:
        """Fresh executable price for a dry-run fill: the ask for a BUY, the bid
        for a SELL; None (no fill) when that side is missing or stale."""
        tick = self.state.latest_tick(instrument, timeout=.02)
        if tick is None or not 0 <= age_seconds(tick.timestamp, now_ist()) <= self.settings.feed.stale_seconds:
            return None
        price = tick.ask_price if side == "BUY" else tick.bid_price
        return price if price and _valid_price(price) else None

    # ------------------------------------------------------- main-loop watchdog
    LOOP_STALL_SECONDS = 75.0
    LOOP_WATCH_INTERVAL = 10.0

    def _start_loop_watchdog(self) -> None:
        """Diagnostics only: if the main loop goes silent (14 Oct 11:48-11:50 it froze
        for ~2.5 min without a trace), dump every thread's stack once per stall."""
        import time as _time
        self._loop_seen = _time.monotonic()

        def watch():
            import faulthandler
            dumped = False
            while not self.stop_event.wait(self.LOOP_WATCH_INTERVAL):
                silent = _time.monotonic() - self._loop_seen
                if silent < self.LOOP_STALL_SECONDS:
                    dumped = False
                    continue
                if dumped:
                    continue
                dumped = True
                try:
                    folder = self.settings.storage.log_path()
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / f"stall-{now_ist():%Y%m%d-%H%M%S}.log"
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(f"Main loop silent for {silent:.0f}s at {now_ist().isoformat()}\n")
                        # Stack evidence must survive a diagnostic accessor fault.
                        faulthandler.dump_traceback(file=handle, all_threads=True)
                        import json
                        diagnostic = {"cycle_phase": getattr(self, "_cycle_phase", "UNKNOWN"),
                            "phase_elapsed_seconds": _time.monotonic() - getattr(self, "_phase_started", _time.monotonic()),
                            "process_cpu_seconds": _time.process_time(),
                            "risk": self.live_safety.status() if getattr(self, "live_safety", None) else {},
                            "feed": self.feed.health() if getattr(self, "feed", None) else {}}
                        handle.write(json.dumps(diagnostic, default=str) + "\n")
                    LOGGER.error("Main loop silent for %.0fs; thread stacks written to %s", silent, path.name)
                except Exception:
                    LOGGER.exception("Stall diagnostics failed")

        threading.Thread(target=watch, name="loop-watchdog", daemon=True).start()

    def on_idle(self) -> None:
        import time as _time
        self._loop_seen = _time.monotonic()
        if not getattr(self, "live_safety", None):
            self.monitor_position()
        moment = now_ist()
        if self._last_heartbeat is None or (moment - self._last_heartbeat).total_seconds() >= 5:
            self.publish_status(moment)
        safety = getattr(self, "live_safety", None)
        if safety:
            # P0 2026-10-22: the one-time persistence emergency alert is queued from
            # the main loop (bounded outbox), never from the risk worker.
            notice = safety.emergency_notice()
            if notice:
                try:
                    self.alerts.notify(*notice)
                except Exception:
                    LOGGER.exception("Could not queue the persistence emergency alert")
            self._prime_position_context(moment)

    def _prime_position_context(self, moment) -> None:
        """Stabilization 2026-10-22: a restored position has no cycle snapshot until
        the first 5-minute boundary, so its stops were not evaluated until then.
        As soon as a fresh underlying tick exists, build the context from real
        closed candles and that tick (main thread, bounded lock). Never invents a
        price: the risk worker still requires a fresh contract-matched quote."""
        position = self.engine.position
        if position is None or not position.is_open or self.engine.last_snapshot is not None:
            return
        tick = self.state.latest_tick(self.settings.instruments.underlying_key, timeout=.02)
        if tick is None or not 0 <= age_seconds(tick.timestamp, moment) <= self.settings.feed.stale_seconds:
            return
        try:
            inputs = self.build_inputs(moment)
            if inputs is None:
                return
            snapshot = self.engine.build_snapshot(inputs)
        except Exception:
            LOGGER.exception("Could not build the restored position's context")
            return
        if self.engine.position_lock.acquire(timeout=.1):
            try:
                if self.engine.last_snapshot is None:
                    self.engine.last_snapshot = snapshot
                    LOGGER.info("Restored position %s: context built from a fresh tick at %s",
                                position.position_id, f"{tick.timestamp:%H:%M:%S}")
            finally:
                self.engine.position_lock.release()

    def _notify_shadow_agent_alert(self, subject: str, body: str) -> dict:
        any_delivered = self.alerts.notify(subject, body)
        results = self.alerts.last_deliveries
        email_delivered = any(result.channel == "email" and result.delivered for result in results)
        return {
            "status": "EMAIL_DELIVERED" if email_delivered else
                     "EMAIL_NOT_DELIVERED" if "email" in self.settings.alerts.channels else
                     "EMAIL_NOT_ENABLED",
            "any_channel_delivered": any_delivered,
        }

    def _schedule_status(self, moment, stopped):
        state = "STOPPED" if stopped else self.scheduler.state.value
        result = {"state": state, "interval_minutes": self.scheduler.interval,
                  "next_cycle_at": None, "next_market_open_at": None}
        if stopped:
            return result
        try:
            if self.scheduler.state is SessionState.MARKET_OPEN:
                result["next_cycle_at"] = self.scheduler.next_run_at(moment).isoformat()
            elif self.scheduler.state in {SessionState.STARTING, SessionState.WAITING_FOR_MARKET}:
                next_open = self.calendar.next_open(moment)
                if next_open is not None:
                    result["next_market_open_at"] = next_open.isoformat()
                    result["next_cycle_at"] = self.scheduler.next_run_at(next_open).isoformat()
        except Exception as error:
            result["calculation_error"] = type(error).__name__
        return result

    def publish_status(self, moment=None, stopped=False) -> None:
        moment = moment or now_ist()
        try:
            writer = getattr(self, '_heartbeat_writer', None)
            writer_status = writer.status() if writer is not None else {"healthy": True}
            monitor = self.live_safety.status() if getattr(self, "live_safety", None) else {}
            payload = {
                "timestamp": moment.isoformat(), "running": not stopped,
                "feed": str(self.feed.state) if self.feed else "DISCONNECTED",
                "last_tick": self.state.underlying_updated_at.isoformat() if self.state.underlying_updated_at else None,
                "last_analyzed_candle": self.last_analyzed_candle.isoformat() if self.last_analyzed_candle else None,
                "ai_enabled": self.settings.ai.is_active(), "ai_available": self.analyzer.available(),
                "ai_calls_today": getattr(self.analyzer, "calls_today", 0),
                "ai_recovery": self.analyzer.status() if hasattr(self.analyzer, 'status') else {},
                "alert_channels": dict(self.alerts.channel_status()),
                "storage_healthy": self.journal.healthy and writer_status['healthy'],
                "heartbeat_writer": writer_status,
                "position_monitor": monitor,
                # rc-.9: overall operational health (risk monitor, journal, outbox,
                # heartbeat) from this same snapshot; watcher and dashboard read it.
                "operational_health": self.operational_health(monitor, writer_status),
                "feed_diagnostics": self.feed.health() if self.feed else {},
                "unpriced_exit_blocks_entries": self.risk.state.valuation_incomplete,
                # 24 Oct: from all exposure evidence; None = an OPEN position is evidenced
                # but not reconstructed (UNRESOLVED), never reported as flat.
                "paper_position_open": self._paper_position_open(),
                "real_orders_enabled": (getattr(self, "live", None) is not None and not self.live.dry),
                "news": self.news.snapshot(moment),
                "gift_nifty": self.gift.snapshot(moment, self.state.closed_candles()),
                "shadow_agents": self.shadow_agents.status(),
                "orderflow": (self.orderflow.status() if getattr(self, "orderflow", None) is not None
                              else {"enabled": False}),
                "live_orders": (self.live.status() if getattr(self, "live", None) is not None
                                else {"mode": "PAPER"}),
                "market_evidence": (self.market_evidence.status() if getattr(self, "market_evidence", None) is not None
                                    else {"mode": self.settings.market_evidence.effective_mode,
                                          "reason": getattr(self, "market_evidence_reason", None)}),
                "analysis_schedule": self._schedule_status(moment, stopped),
            }
            if writer is not None:
                if not writer.submit(payload):
                    raise OSError('Heartbeat writer closed')
            else:
                write_status(self.settings.storage.data_path() / 'runtime_status.json', payload)
            self._last_heartbeat = moment
        except OSError:
            self.journal.healthy = False
            LOGGER.exception("Runtime heartbeat could not be saved; entries blocked")

    # ------------------------------------------------------------ chain refresh

    def refresh_option_chain(self, force: bool = False) -> bool:
        """Re-read the chain, honouring the configured refresh budget."""
        expiry = self.registry.expiry
        if expiry is None:
            return False
        if not force and self.last_chain_fetch is not None:
            elapsed = age_seconds(self.last_chain_fetch)
            if elapsed < self.settings.feed.option_chain_refresh_seconds:
                return True
        try:
            safety = getattr(self, "live_safety", None)
            chain = (safety.io.call_if_idle(lambda: self.chain_service.fetch(expiry), 10)
                     if safety else self.chain_service.fetch(expiry))
            if chain is None:
                raise BrokerError("Option chain deadline exceeded; entries halted")
        except BrokerError as error:
            self.monitor.record_chain_failure(str(error))
            LOGGER.warning("Option chain refresh failed: %s", error)
            self.journal.write_event("WARNING", "option_chain", "refresh failed",
                                     str(error))
            return False
        if not chain.strikes:
            self.monitor.record_chain_failure("no strikes returned")
            return False
        self.state.set_option_chain(chain)
        self.last_chain_fetch = chain.fetched_at
        self.monitor.record_chain_success()
        return True

    # ------------------------------------------------------------------ cycle

    def _candle_quality(self, last) -> tuple[str, ...]:
        """P0 (11 Nov 2026): fail-closed data-quality verdict on the decision candle.
        Any failure here (including an exception) blocks new entries only."""
        if last is None:
            return ()
        try:
            if getattr(self, "candle_gate", None) is None:
                from app.market_data.candle_quality import CandleQualityGate
                self.candle_gate = CandleQualityGate(
                    journal_event=lambda level, source, message: self.journal.write_event(level, source, message))
            health = self.feed.health() if self.feed is not None else {}
            connected = health.get("connected_at") if isinstance(health, dict) else None
            return self.candle_gate.check(
                last, self.state.closed_candles_1m(), self.state.analysis_coverage(last.start),
                connected_since=connected, live_since=self.live_since,
                interval_minutes=self.settings.strategy.analysis_interval_minutes,
                max_silence_seconds=self.settings.feed.stale_seconds)
        except Exception as error:                  # never fail open
            LOGGER.exception("Candle-quality check failed; entries blocked")
            return (f"CANDLE_QUALITY: check failed ({type(error).__name__}); entries blocked",)

    def build_inputs(self, moment: datetime) -> CycleInputs | None:
        """Collect everything the engine needs for this boundary."""
        closed = self.state.closed_candles()
        prior_days = [c.start.date() for c in closed if c.closed and c.start.date() < moment.date()]
        self.gift.set_reference_day(max(prior_days) if prior_days else None)
        last = self.state.last_closed_candle()
        spot = self.state.spot
        if spot is None:
            LOGGER.warning("No spot price available; skipping this cycle")
            return None

        vix_change, vix_percent = self.state.vix_change()
        vix_fresh = 0 <= age_seconds(self.state.vix_updated_at, moment) <= self.settings.feed.vix_stale_seconds
        segments = self.state.segment_status
        session_open = self.calendar.is_open(moment) and all(
            segments.get(key, "NORMAL_OPEN") == "NORMAL_OPEN"
            for key in ("NSE_INDEX", "NSE_FO"))
        # Recency-based: a write that failed and then recovered must not keep
        # signals blocked. `write_failures` is a lifetime counter and is
        # deliberately NOT used here.
        self.monitor.disk_writable = (self.journal.healthy
                                      and self.store.recently_healthy
                                      and (self._heartbeat_writer is None or self._heartbeat_writer.status()['healthy'])
                                      and self.store.writable())
        self.monitor.alerts_healthy = self.alerts.healthy()
        self.monitor.ai_available = self.analyzer.available()
        quality = self._candle_quality(last) if session_open else ()
        health = self.monitor.report(
            feed_state=self.feed.state if self.feed is not None else FeedState.DISCONNECTED,
            underlying_updated_at=self.state.underlying_updated_at,
            option_chain_updated_at=self.state.option_chain_updated_at,
            vix_updated_at=self.state.vix_updated_at,
            last_closed_candle=last,
            indicators_ready=self.indicators_ready,
            market_open=session_open,
            reference=moment,
            candle_quality_reasons=quality,
        )
        percentile, history_days = premium_checks.vix_percentile(
            self.state.vix if vix_fresh else None, self.vix_daily_closes)
        return CycleInputs(
            closed_candles=closed, spot=spot,
            option_chain=self.state.option_chain, health=health,
            vix_percentile=percentile, vix_history_days=history_days,
            vix=self.state.vix if vix_fresh else None,
            vix_change=vix_change if vix_fresh else None,
            vix_change_percent=vix_percent if vix_fresh else None,
            vix_short_term_change=self.state.vix_short_term_change() if vix_fresh else None,
            expiry=self.registry.expiry, now=moment,
            news_context=self.news.snapshot(moment),
            gift_context=self.gift.snapshot(moment, closed),
        )

    def run_cycle(self, tick: Tick) -> None:
        """One scheduled analysis cycle."""
        import time
        def phase(name):
            self._cycle_phase, self._phase_started = name, time.monotonic()
        phase("CANDLE_JOURNAL")
        moment = tick.fired_at
        self._roll_day_if_needed(moment)
        if getattr(self, "live_safety", None) and self.live_safety.latched == "DAY_ROLL_REQUIRES_RESTART":
            return

        self.state.close_due_candles(moment)
        new_candles = self.state.closed_candles()
        minute_candles = self.state.closed_candles_1m()
        self.journal.write_candles(new_candles, self.settings.strategy.analysis_interval_minutes)
        self.journal.write_candles(minute_candles, 1)
        # At the S3 decision the chain must be read after 09:30:00 (audit #5).
        phase("CHAIN_REFRESH")
        self.refresh_option_chain(force=self._in_s3_decision_window(moment))
        self._subscribe_options()

        if not self.indicators_ready:
            # Warm-up may complete once enough live bars have closed.
            required = self.settings.strategy.warmup_candles_needed()
            if len(self.state.closed_candles()) >= required:
                self.indicators_ready = True
                LOGGER.info("INDICATORS_READY=true (reached from live candles)")

        # Timestamp actual observation after REST returns, never backdate it.
        moment = now_ist()
        phase("BUILD_INPUTS")
        inputs = self.build_inputs(moment)
        if inputs is None:
            return

        last = self.state.last_closed_candle()
        if last is not None and self.last_analyzed_candle is not None and last.start <= self.last_analyzed_candle:
            return
        if last is not None and already_analysed(getattr(self, "_recovered", None) or
                                                 _EmptyRecovery(), last.start):
            LOGGER.info("Candle %s was already analysed before the restart; skipping",
                        f"{last.start:%H:%M}")
            return

        # Paper-only S3 forward test: observes the same inputs, never trades,
        # and never touches the engine's positions or risk state. It runs BEFORE
        # the engine so a slow AI review cannot push its fill past the 60-second
        # window of its execution protocol.
        s3_inputs, verified = self._s3_reference(inputs, moment)
        for tracker in (self.s3_forward, self.s3_ltp_forward):
            tracker.on_cycle(s3_inputs, self.store, self.risk.lot_size(), moment,
                             expiries=self.registry.all_expiries, reference_verified=verified)
        phase("STRATEGY_AI_AND_COMMIT")
        result = self.engine.run_cycle(inputs, new_candles=new_candles,
                                       minute_candles=minute_candles)
        phase("SHADOW_REPORTS")
        safety = getattr(self, "live_safety", None)
        if safety:
            safety.reports.call(lambda: self.shadow_agents.submit(result, inputs.closed_candles), .1)
        else:
            self.shadow_agents.submit(result, inputs.closed_candles)
        # Separate research artifact: never enters the decision or risk score.
        try:
            import json
            from app.analysis.chart_context import analyze
            context = analyze(inputs.closed_candles, moment)
            def save_context():
                folder = self.store.root / "chart_context"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{moment:%H%M%S}.json").write_text(
                    json.dumps(context, indent=2), encoding="utf-8")
            if safety:
                safety.reports.call(save_context, .1)
            else:
                save_context()
        except Exception:
            LOGGER.exception("Shadow chart context failed; engine unaffected")
        self._submit_market_evidence(inputs, result)
        if last is not None:
            self.last_analyzed_candle = last.start
        self._log_cycle(result)

        if self.risk.must_exit_now(moment):
            closing = self.engine.force_close(result.snapshot)
            if closing is not None:
                self._log_cycle(closing)

    def _submit_market_evidence(self, inputs, result) -> None:
        """Shadow only (app/market_evidence): runs after the decision is final, copies
        the cycle into an immutable input and hands it to the evidence worker with a
        non-blocking put. Nothing here can change, delay or block a decision."""
        try:
            if self.settings.market_evidence.effective_mode == "off":
                return
            if self.market_evidence is None and self.market_evidence_reason is None:
                from app.market_evidence import recorder
                self.market_evidence, self.market_evidence_reason = recorder.build(
                    self.settings, self.day.isoformat(), self.store.root)
                if self.settings.market_evidence.downgraded:
                    LOGGER.warning("MARKET_EVIDENCE_MODE=%s is not supported in v1; running as shadow",
                                   self.settings.market_evidence.mode)
            if self.market_evidence is None:
                return
            from app.market_evidence.recorder import capture
            orderflow = getattr(self, "orderflow", None)
            key = orderflow.instrument_key if orderflow is not None and orderflow.enabled else None
            # engine_version is filled in by the worker (no file reads on this thread).
            self.market_evidence.submit(capture(inputs, result, self.settings, key))
        except Exception:
            LOGGER.exception("Market evidence capture failed; engine unaffected")

    S3_OPENING_BARS = (dtime(9, 15), dtime(9, 20), dtime(9, 25))

    @staticmethod
    def _in_s3_decision_window(moment: datetime) -> bool:
        clock = moment.timetz().replace(tzinfo=None)
        return dtime(9, 30) <= clock <= dtime(9, 31)

    def _s3_reference(self, inputs, moment):
        """Confirm the 09:15–09:25 bars before the S3 decision (audit #3).

        A session that starts (or reconnects) mid-bar rebuilds that bar from
        partial ticks. At the decision the bars are re-read from the REST
        intraday endpoint — the same source as the research history — and
        substituted. A bar the REST call cannot supply counts as verified only if
        the feed was live for its whole duration. Returns (inputs, verified).
        """
        if not self._in_s3_decision_window(moment):
            return inputs, True
        from app.market_data.candle_builder import candles_from_rows
        key = self.settings.instruments.underlying_key
        rest = {}
        try:
            safety = getattr(self, "live_safety", None)
            rows = (safety.io.call_if_idle(lambda: self.client.intraday_candles(key, "minutes", 5), 10, [])
                    if safety else self.client.intraday_candles(key, "minutes", 5))
            for candle in candles_from_rows(key, 5, rows, has_volume=False):
                clock = candle.start.timetz().replace(tzinfo=None)
                if (candle.start.date() == moment.date() and clock in self.S3_OPENING_BARS
                        and candle.start + timedelta(minutes=5) <= moment):
                    rest[candle.start] = candle
        except BrokerError as error:
            LOGGER.warning("S3 opening-bar REST check failed: %s", error)
        verified = True
        for clock in self.S3_OPENING_BARS:
            start = datetime.combine(moment.date(), clock, IST)
            if start not in rest and (self.live_since is None or self.live_since > start):
                verified = False
        if rest:
            merged = {c.start: c for c in inputs.closed_candles}
            merged.update(rest)
            inputs = replace(inputs, closed_candles=[merged[k] for k in sorted(merged)])
        if not verified:
            LOGGER.warning("S3 opening bars not verified complete; S3 will record NO_DATA")
        return inputs, verified

    def _roll_day_if_needed(self, moment: datetime) -> None:
        today = moment.date()
        if today == self.day:
            return
        if getattr(self, "live_safety", None):
            # Do not silently replace the ordered journal owned by the worker.
            self.live_safety.latched = "DAY_ROLL_REQUIRES_RESTART"
            return
        LOGGER.info("Rolling to a new trading day: %s", today.isoformat())
        self.day = today
        self.store = CsvStore(self.settings, today)
        self.journal = Journal(self.settings, self.store, today)
        self.last_analyzed_candle = None
        self.journal.prepare()
        self.engine.journal = self.journal
        if getattr(self, "live", None) is not None:
            from app.live import executor as live_executor
            self.live.stopping.set()
            self.live = live_executor.build(
                self.settings, lambda subject, body: self.alerts.notify(subject, body), today)
            self.engine.live = self.live
            self.live.start()
            self.live.premium_source = self._live_premium
            self.live.quote_source = self._live_quote
            self.live.paper_open = self._paper_open      # U4 cleanup survives the day roll
            self.live.start_worker()
        self.risk.roll_day(today)
        self.alerts.state = AlertState()
        if isinstance(self.analyzer, ai_analyzer.LLMAnalyzer):
            self.analyzer.reset_daily_counters()
            budget = CallBudget(self.store.root / "ai_usage.json")
            self.analyzer._calls_today = budget.count
            self.analyzer.before_call = budget.reserve
        try:
            self.registry.refresh(today)
            self.risk.lot_size_override = self.registry.lot_size
            self.state.set_expiry(self.registry.expiry or "")
        except BrokerError as error:
            LOGGER.warning("Could not refresh contracts for the new day: %s", error)

    def _log_cycle(self, result) -> None:
        """The compact operational console output."""
        snapshot, signal = result.snapshot, result.signal
        stamp = f"{snapshot.timestamp:%H:%M}"
        interval = self.settings.strategy.analysis_interval_minutes
        print(f"{stamp} | NIFTY {snapshot.spot:,.0f} | {interval}M CLOSED "
              f"| {snapshot.regime} | {snapshot.structure.structure}")
        print(f"{stamp} | CALL {signal.bullish_score:.1f} | PUT {signal.bearish_score:.1f}")
        if result.ai.available and result.ai.raw_valid:
            print(f"{stamp} | AI {result.ai.decision} {result.ai.confidence}")
        if result.risk is not None:
            print(f"{stamp} | RISK {'PASS' if result.risk.approved else 'BLOCKED'}"
                  + ("" if result.risk.approved else f" ({result.risk.reasons[0]})"))
        print(f"{stamp} | {result.decision}")
        news = snapshot.news_context
        if news:
            print(f"{stamp} | NEWS {news.get('status', 'UNKNOWN')} "
                  f"| {len(news.get('articles', []))} recent articles | limited company coverage")
        if not snapshot.health.may_signal:
            print(f"{stamp} | BLOCKED: {snapshot.health.blocking_reasons[0]}")

    # ------------------------------------------------------------------- run

    def run(self, max_ticks: int | None = None) -> int:
        """The live paper-analysis session. Returns a shell exit code."""
        self._install_signal_handlers()
        acquired, note = self.acquire_lock()
        if not acquired:
            print(f"Refusing to start: {note}", file=sys.stderr)
            return 1
        if note:
            print(f"Warning: {note}")
        from app.utils.durable_artifacts import atomic_json
        self.run_id = self.shadow_agents.run_id
        self.run_manifest = self.settings.storage.data_path() / 'runs' / (self.run_id + '.json')
        self.run_record = {"run_id": self.run_id, "day": str(now_ist().date()),
                           "started_at": now_ist().isoformat(), "state": "RUNNING"}
        atomic_json(self.run_manifest, self.run_record)
        self.shadow_agents.ledger.interrupt_prior()
        self._clear_stop_file()
        self._heartbeat_writer = HeartbeatWriter(self.settings.storage.data_path() / 'runtime_status.json')
        self._start_loop_watchdog()
        try:
            self.recover_state()
        except BrokerError as error:
            LOGGER.error("%s", error)
            # U4: no session will manage an open live position: close it first.
            self.abandon_live("SESSION_NOT_STARTED: " + type(error).__name__, lock_held=True)
            self.release_lock()
            return 1
        if getattr(self, "live", None) is not None:
            # From here the paper state is known: a live position without its paper
            # position (lost exit, not restored) is closed by the executor (U4).
            self.live.paper_open = self._paper_open
        if self.recovered_notes:
            for note in self.recovered_notes:
                print(f"Recovered: {note}")

        try:
            with keep_awake():
                from app.engine.live_safety import LiveSafety
                self.live_safety = LiveSafety(self)
                self.warm_up()
                prior_days = [c.start.date() for c in self.state.closed_candles()
                              if c.closed and c.start.date() < now_ist().date()]
                self.gift.set_reference_day(max(prior_days) if prior_days else None)
                self.gift.start()
                self.start_feed()
                self.news.start()
                self.scheduler.run(self.calendar, self.run_cycle, max_ticks=max_ticks)
        except KeyboardInterrupt:
            LOGGER.info("Interrupted by the operator")
        finally:
            self.shutdown()
        return 0

    def _install_signal_handlers(self) -> None:
        def handle(signum, frame):
            print("\nShutdown requested; closing cleanly...")
            self.stop_event.set()
            self.scheduler.stop()

        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal_module, name, None)
            if sig is None:
                continue
            try:
                signal_module.signal(sig, handle)
            except (ValueError, OSError):
                # Not on the main thread, or unsupported on this platform.
                pass

    def acquire_lock(self) -> tuple[bool, str]:
        """Refuse to start when another live session is already running.

        Two concurrent sessions append to the same CSV files and would both
        analyse the same candle, producing duplicate journal rows and potentially
        duplicate alerts. A stale lock from a crashed run is detected by checking
        whether the recorded process is actually alive.
        """
        import os

        lock = self.lock_file
        try:
            # validate() may already hold it (taken before the live reconciliation).
            if self.session_lock.handle is None and not self.session_lock.acquire():
                return False, "another session holds the lock or the lock is unavailable"
            lock.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.session_lock.release()
            return False, f"could not create the lock directory ({type(error).__name__})"

        if lock.exists():
            try:
                recorded = int(lock.read_text(encoding="utf-8").split()[0])
            except (OSError, ValueError, IndexError):
                recorded = None
            if recorded is not None and recorded != os.getpid() and _process_alive(recorded):
                self.session_lock.release()
                return False, (
                    f"another live session is already running (process {recorded}). "
                    f"Stop it first, or delete {lock} if you are certain it is gone.")
            LOGGER.warning("Clearing a stale session lock from process %s", recorded)

        try:
            lock.write_text(f"{os.getpid()} {now_ist().isoformat()}\n", encoding="utf-8")
        except OSError as error:
            self.session_lock.release()
            return False, f"could not write the lock file ({type(error).__name__})"
        return True, ""

    def _take_session_lock(self) -> bool:
        """Hold this process's session lock (kept; run() reuses it). False when another
        session holds it or the lock file cannot be used (never raises)."""
        if self.session_lock.handle is not None:
            return True
        try:
            return self.session_lock.acquire()
        except OSError:
            LOGGER.exception("Session lock unavailable")
            return False

    def _other_session_running(self) -> bool:
        """True when another process holds the session lock (probe; never kept)."""
        from app.utils.session_lock import SessionLock
        if self.session_lock.handle is not None:
            return False                # this process owns it
        probe = SessionLock(self.session_lock.path)
        try:
            if not probe.acquire():
                return True
        except OSError:
            return True                 # unknown: treated as owned by someone else
        probe.release()
        return False

    def _paper_open(self, paper_id: str) -> bool:
        position = self.engine.position
        return position is not None and position.position_id == paper_id and position.is_open

    def abandon_live(self, reason: str, lock_held: bool = False) -> bool:
        """A session that cannot run closes its own open live position (U4): nothing
        else would exit it. Never touches a record another running session owns."""
        live = getattr(self, "live", None)
        if live is None or live.flat():
            return True
        from app.utils.session_lock import SessionLock
        owner = None
        if not lock_held and self.session_lock.handle is None:
            # Held for the whole close: no other session can start managing it meanwhile.
            owner = SessionLock(self.session_lock.path)
            try:
                if not owner.acquire():
                    return False
            except OSError:
                LOGGER.exception("Session lock unavailable; live position left to its exchange stop")
                return False
        try:
            LOGGER.error("Closing the open live position: %s", reason)
            return live.close_all(reason, 60)
        finally:
            if owner is not None:
                owner.release()

    def release_lock(self) -> None:
        import os

        try:
            if self.lock_file.exists():
                recorded = self.lock_file.read_text(encoding="utf-8").split()[0]
                if recorded == str(os.getpid()):
                    self.lock_file.unlink(missing_ok=True)
        except (OSError, IndexError):
            LOGGER.debug("Could not release the session lock")
        finally:
            self.session_lock.release()

    def _clear_stop_file(self) -> None:
        """Remove a leftover STOP so it cannot kill the session it is starting."""
        try:
            self.stop_file.parent.mkdir(parents=True, exist_ok=True)
            self.stop_file.unlink(missing_ok=True)
        except OSError:
            LOGGER.warning("Could not clear the stop file; create it elsewhere to stop")

    def shutdown(self) -> None:
        """Clean shutdown: close the position, seal candles, write the report."""
        LOGGER.info("Shutting down")
        safety = getattr(self, "live_safety", None)
        if safety:
            safety.stop.set()
            safety.worker.join(1)
        self._clear_stop_file()
        try:
            self.state.flush_candles()
            self.journal.write_candles(self.state.closed_candles(),
                                       self.settings.strategy.analysis_interval_minutes)
            self.journal.write_candles(self.state.closed_candles_1m(), 1)
        except Exception:
            LOGGER.exception("Failed to flush candles during shutdown")

        try:
            if self.engine.position is not None and self.engine.position.is_open:
                inputs = self.build_inputs(now_ist())
                if inputs is not None:
                    snapshot = self.engine.build_snapshot(inputs)
                    # P0 2026-10-22 (PR06): the same data contract as the live risk
                    # worker. Without a connected feed the chain is not an executable
                    # quote: the mandatory close is explicitly unpriced.
                    feed_down = safety and (not self.feed or self.feed.state is not FeedState.CONNECTED)
                    closing = (self.engine.force_close(snapshot, premium_override=None) if feed_down
                               else self.engine.force_close(snapshot))
                    if closing is not None:
                        self._log_cycle(closing)
        except Exception:
            LOGGER.exception("Failed to close the paper position during shutdown")
        if getattr(self, "live", None) is not None:
            # Real exits queued by the close above must reach the broker first.
            try:
                drained = self.live.drain(60)
                if not self.live.flat():
                    # U4: nothing manages it once the engine stops: close it now.
                    drained = self.live.close_all("ENGINE_SHUTDOWN", 60) and drained
                if not drained or not self.live.flat():
                    trade = self.live.open_trade()
                    self.live.notify("shutdown with a live position",
                                     "The engine stopped while a real position or order may be open. "
                                     + ("The exchange stop stays in place; " if trade is not None and trade.stop_order_id
                                        else "There may be NO stop at the exchange; ") + "check the Upstox app now.")
            finally:
                self.live.stopping.set()
        position = self.engine.position
        if position is not None and position.is_open:
            # P0 2026-10-22 (PR05): never invented as closed. Stays OPEN, recorded
            # as UNRESOLVED, and the safety marker cannot become CLEAN.
            LOGGER.error("Paper position %s is still OPEN at shutdown: UNRESOLVED, reconcile before the next session",
                         position.position_id)
            try:
                self.journal.write_event("ERROR", "shutdown", "position UNRESOLVED at shutdown",
                                         position.position_id)
            except Exception:
                LOGGER.exception("Could not journal the unresolved position")

        # An S3 position still open at shutdown is recorded, never left dangling.
        for tracker in (self.s3_forward, self.s3_ltp_forward):
            tracker.on_shutdown(self.store, now_ist())

        try:
            if self.feed is not None:
                self.feed.stop()
        except Exception:
            LOGGER.exception("Failed to stop the market feed")

        try:
            summary = daily_report.write(self.settings, self.store)
            text = daily_report.render(summary)
            try:
                blocked = blocked_review.write(self.settings, self.store,
                                               self.risk.lot_size())
                text += "\n\n" + blocked_review.render(blocked)
            except Exception:
                LOGGER.exception("Failed to review blocked signals")
            if self.settings.s3_forward_enabled:
                try:
                    from app.strategies.s3_gap_fill import forward_summary
                    text += "\n\n" + forward_summary(self.settings.storage.data_path())
                except Exception:
                    LOGGER.exception("Failed to summarise the S3 forward test")
            print("\n" + text)
            self.alerts.notify("[PAPER] NIFTY daily summary", text)
        except Exception:
            LOGGER.exception("Failed to build the daily report")

        try:
            self.journal.write_event("INFO", "shutdown", "session ended",
                                     f"cycles={self.engine.cycles}")
            # 24 Oct: under the recoverable policy LiveSafety.close() drains the
            # outbox after position finality; closing it here cut the daily
            # summary's SMTP send off mid-way (23 Oct: left SENDING).
            if not getattr(self.alerts, "defer_close", False):
                self.alerts.close()
        except Exception:
            LOGGER.exception("Failed during final cleanup")

        self.publish_status(stopped=True)

    def _paper_position_open(self):
        safety = getattr(self, "live_safety", None)
        if safety is not None:
            state = safety.exposure()["state"]
            return None if state == "UNRESOLVED" else state != "FLAT"
        return bool(self.engine.position and self.engine.position.is_open)

    def operational_health(self, monitor=None, writer_status=None):
        from app.engine.live_safety import operational_health
        if monitor is None:
            monitor = self.live_safety.status() if getattr(self, "live_safety", None) else {}
        if writer_status is None:
            writer = getattr(self, '_heartbeat_writer', None)
            writer_status = writer.status() if writer is not None else {"healthy": True}
        return operational_health(monitor, self.journal.healthy, writer_status)

    def close(self) -> None:
        states = {}
        try:
            services = [('news', self.news), ('gift', self.gift), ('shadow', self.shadow_agents),
                        ('live_safety', getattr(self, 'live_safety', None)),
                        ('orderflow', getattr(self, 'orderflow', None)),
                        ('market_evidence', getattr(self, 'market_evidence', None)),
                        ('broker', self.client.session),
                        ('heartbeat', getattr(self, '_heartbeat_writer', None)),
                        ('feed', getattr(self, 'feed', None))]
            for name, service in services:
                try:
                    result = service.close() if service is not None else True
                    states[name] = 'INCOMPLETE' if result is False else 'DRAINED'
                except Exception:
                    states[name] = 'FAILED'
                    LOGGER.exception('Cleanup failed for %s', name)
            if getattr(self, 'run_manifest', None):
                from app.utils.durable_artifacts import atomic_json
                self.run_record.update(state='CLOSED', closed_at=now_ist().isoformat(),
                                       cleanup=states, shadow_state=states['shadow'],
                                       orderflow_state=states['orderflow'])
                atomic_json(self.run_manifest, self.run_record)
        finally:
            self.release_lock()


class _EmptyRecovery:
    """Stand-in so `already_analysed` works before recovery has run."""

    last_candle_start = None


def _valid_price(value) -> bool:
    """A usable quote: a finite, positive number (P0 2026-10-22)."""
    import math
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (TypeError, ValueError):
        return False


def _process_alive(pid: int) -> bool:
    """Whether `pid` is a running Python process, without signalling it.

    Windows reuses process ids, above all after a reboot: a crashed session's id then belongs
    to some unrelated program. The caller already holds the OS session lock, so only another
    Python process can be a session this check needs to refuse for."""
    if pid <= 0:
        return False
    try:
        import os
        if os.name != "nt":
            from pathlib import Path
            command = Path(f"/proc/{pid}/cmdline")
            if Path("/proc/self/cmdline").exists():
                return command.exists() and b"python" in command.read_bytes().split(b"\0", 1)[0].lower()
            os.kill(pid, 0)
            return True
        import csv
        import subprocess
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return True                 # the check failed: assume alive
        return any(len(row) > 1 and row[1] == str(pid) and row[0].lower().startswith("py")
                   for row in csv.reader(result.stdout.splitlines()))
    except ProcessLookupError:
        return False
    except Exception:
        # If the check itself fails, assume alive: refusing to start is the
        # safer error, because a duplicate session corrupts the journal.
        return True
