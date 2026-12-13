"""The intelligence collector: a separate process, never part of the trading Runner.

Guarantees (each covered by tests/test_intel_*.py):
* Isolation: imports only `intel.*`, the standard library and two side-effect-free
  helpers (`app.utils.time_utils`, `app.utils.session_lock`). No runner, engine,
  strategy, broker-websocket or LLM module is ever imported.
* Quiet window: from 09:29:30 to 09:31:00 IST (S3's decision) it makes no
  request and writes nothing; the store refuses writes in that window too.
* Budget: a network source is polled only if its persistent daily budget and
  minimum spacing allow it, reserved BEFORE the request.
* Restart-safe: append-only store, deduplicated; a single instance lock.
* Failures are recorded as UNAVAILABLE status records (error type only, never
  response bodies or credentials) and never stop the loop.
* Phase 2: one network request per poll, matched 1:1 by a budget reservation
  (the source's gate is armed only after the reservation is on disk); no
  network request between network_pause_start and network_pause_end (wider
  than the quiet window); network polling pauses while the trading session
  reports itself unhealthy; consecutive failures back off exponentially; a
  poll may return at most MAX_RECORDS_PER_POLL records.
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from app.utils.session_lock import SessionLock
from app.utils.time_utils import IST
from intel.budget import ApiBudget
from intel.config import IntelConfig
from intel.fsutil import replace_with_retry
from intel.health import PAUSE_STATES, trading_health
from intel.schema_check import SchemaMismatch
from intel.store import IntelStore, QuietWindowError, make_record

MAX_SLEEP_SECONDS = 15.0
MAX_RECORDS_PER_POLL = 500
MAX_BACKOFF = timedelta(hours=6)
# 17 Oct: polls made right after a Windows resume failed with NETWORK (Wi-Fi not yet
# up); stacked across two wakes, backoff pushed sources 5 h out with the network fine.
# Local connectivity failures are retried within 15 min, and a resume (loop gap) clears
# failure counts and re-polls after a short grace. Budgets still bound every request.
NETWORK_BACKOFF_MAX = timedelta(minutes=15)
RESUME_GAP_SECONDS = 120
RESUME_GRACE = timedelta(seconds=60)
NETWORK_SOURCES = ("instrument_masters", "global_indices", "mcx_crude", "news_upstox",
                   "news_sentiment", "market_news", "public_news_feeds", "institutional_flows",
                   "official_feeds", "official_impact")


def build_sources(config: IntelConfig, client_factory=None, clock=None):
    """Instantiate enabled sources. Blocked sources are refused even if enabled."""
    from intel.sources import blocked
    from intel.sources.calendar import CalendarSource
    sources, root = [], Path(config.data_dir)
    now = (clock or (lambda: datetime.now(IST)))()
    for name, source in config.sources.items():
        if not source.enabled:
            continue
        if name in blocked.BLOCKED:
            blocked.refuse(name)
        if name == "calendar":
            sources.append(CalendarSource(Path(source.file)))
            continue
        if name not in NETWORK_SOURCES:
            raise ValueError(f"no adapter for source '{name}'")
        if not source.network:
            raise ValueError(f"source '{name}' makes requests and must be declared network=true")
        sources.append(_network_source(name, source, config, root, client_factory, now))
    return sources


def _network_source(name, source, config, root, client_factory, now):
    from intel.sources import global_indices, masters, mcx_crude, news_upstox
    from intel.upstox_read import ReadOnlyClient, env_file_token
    if client_factory is None:
        def client_factory(source_name):
            return ReadOnlyClient(token_provider=env_file_token(config.credentials_env_file))
    options = source.options
    if name == "news_sentiment":
        # Shadow labels for stored news; its own OpenAI key and budget, never an Upstox call.
        from intel.sources import news_sentiment
        universe = news_upstox.load_universe(Path(__file__).parent / "news_universe.json")
        symbols = {c["instrument_key"]: c["symbol"] for c in universe}
        transport = options.get("_transport")
        if transport is not None:                       # tests only
            return news_sentiment.NewsSentimentSource(IntelStore(root), transport, options, symbols)
        return news_sentiment.build(IntelStore(root), options, config.credentials_env_file, symbols)
    if name == "market_news":
        # Index-impact labels for stored headlines; OpenAI only, never an Upstox call.
        from intel.sources import market_news
        transport = options.get("_transport")
        if transport is not None:                       # tests only
            return market_news.MarketNewsSource(IntelStore(root), transport, options)
        return market_news.build(IntelStore(root), options, config.credentials_env_file)
    if name == "public_news_feeds":
        from intel.sources.public_feeds import PublicFeedsSource
        return PublicFeedsSource(options.get("feeds", []), options)
    if name == "official_feeds":
        # 2026-10-27: central banks, regulators, governments (official free feeds only).
        from intel.sources.official_feeds import OfficialFeedsSource
        return OfficialFeedsSource(options.get("feeds", []), options)
    if name == "official_impact":
        # Index-impact labels for official releases, in their own store; OpenAI only.
        from intel.sources import official_impact
        transport = options.get("_transport")
        if transport is not None:                       # tests only
            return official_impact.OfficialImpactSource(IntelStore(root), transport, options)
        return official_impact.build(IntelStore(root), options, config.credentials_env_file)
    client = client_factory(name)
    if name == "institutional_flows":
        from intel.sources.institutional import InstitutionalFlowsSource
        return InstitutionalFlowsSource(client, options)
    if name == "instrument_masters":
        return masters.InstrumentMasterSource(client, root, options.get("segments", masters.DEFAULT_SEGMENTS))
    if name == "global_indices":
        mapping = None
        try:
            rows, _ = masters.load_master(root, "global", now)
            mapping = global_indices.verify_catalog(rows)
        except masters.MasterUnavailable:
            pass                                    # records carry MAPPING_NOT_REVERIFIED
        return global_indices.GlobalIndicesSource(client, options, mapping)
    if name == "mcx_crude":
        return mcx_crude.McxCrudeSource(
            client, lambda moment: masters.load_master(root, "MCX", moment),
            store=IntelStore(root), options=options)
    universe = Path(source.file) if source.file else Path(__file__).parent / "news_universe.json"
    try:
        nse_rows, _ = masters.load_master(root, "NSE", now)
    except masters.MasterUnavailable:
        nse_rows = None
    return news_upstox.NewsUpstoxSource(client, news_upstox.load_universe(universe, nse_rows), options)


class Collector:
    def __init__(self, config: IntelConfig, sources, clock=None, sleeper=None,
                 stop_event: threading.Event | None = None):
        self.config = config
        self.sources = list(sources)
        self.clock = clock or (lambda: datetime.now(IST))
        self.stop_event = stop_event or threading.Event()
        self._sleep = sleeper or (lambda seconds: self.stop_event.wait(seconds))
        self.root = Path(config.data_dir)
        self.store = IntelStore(self.root, quiet_guard=config.in_quiet_window)
        self.lock = SessionLock(self.root / "INTEL.lock")
        self.next_due: dict[str, datetime] = {}
        self.source_status: dict[str, dict] = {}
        self.started_at = None
        self.cycles = 0
        self.failures: dict[str, int] = {}
        self.disabled: dict[str, str] = {}      # source -> schema problem (field names only)
        from intel.connectivity import ConnectivityProbe
        self.connectivity_probe = ConnectivityProbe()
        self._resume_until = None
        self._resume_verified = True
        self._probe_after = None
        self._env_mtime: float | None = None    # credentials file; its content is never read here
        self.stats = {"written": 0, "duplicates": 0, "polls": 0, "skipped_quiet": 0,
                      "skipped_budget": 0, "errors": 0, "skipped_network_pause": 0,
                      "skipped_health": 0, "truncated": 0}

    # --------------------------------------------------------------- control
    @property
    def stop_path(self) -> Path:
        return self.root / self.config.stop_file

    def stop_requested(self) -> bool:
        return self.stop_event.is_set() or self.stop_path.exists()

    def _budget(self, source) -> ApiBudget:
        cfg = self.config.sources[source.name]
        return ApiBudget(self.root / "_budget" / f"{source.name}.json",
                         cfg.max_calls_per_day, cfg.min_call_spacing_seconds)

    def _catch_up_budget(self, source, now) -> ApiBudget | None:
        """The catch-up budget if `source` is in its pre-brief window and may call now."""
        cfg = self.config.sources[source.name]
        if not (source.network and cfg.catch_up and cfg.catch_up.active(now)):
            return None
        budget = ApiBudget(self.root / "_budget" / f"{source.name}_catchup.json",
                           cfg.catch_up.max_calls, cfg.catch_up.min_call_spacing_seconds)
        return budget if budget.allow(now)[0] else None

    def _status(self, state: str) -> None:
        """Atomic heartbeat for operators; written outside the quiet window only."""
        now = self.clock()
        if self.config.in_quiet_window(now):
            return
        document = {"state": state, "pid": os.getpid(),
                    "started_at": self.started_at.isoformat() if self.started_at else None,
                    "updated_at": now.isoformat(), "cycles": self.cycles,
                    "stats": self.stats, "sources": self.source_status,
                    "disabled_for_schema": self.disabled}
        # Operator heartbeat only: a write that still fails after the retry is skipped,
        # never allowed to end the collector (it did, twice, before 2026-10-14).
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            temporary = self.root / "collector_status.tmp"
            temporary.write_text(json.dumps(document, indent=1, default=str), encoding="utf-8")
            replace_with_retry(temporary, self.root / "collector_status.json")
        except OSError:
            self.stats["status_write_failures"] = self.stats.get("status_write_failures", 0) + 1

    # ----------------------------------------------------------------- cycle
    def credentials_changed(self, now) -> bool:
        """The owner renewed the token (the credentials file changed): re-poll sources
        that last failed with HTTP 401 now, instead of after their up-to-6 h backoff.
        Only the file's modification time is read, never its contents."""
        path = self.config.credentials_env_file
        try:
            mtime = Path(path).stat().st_mtime if path else None
        except OSError:
            return False
        previous, self._env_mtime = self._env_mtime, mtime
        if previous is None or mtime == previous:
            return False
        renewed = [s.name for s in self.sources
                   if (self.source_status.get(s.name) or {}).get("reason") == "HTTP_401_TOKEN"]
        for name in renewed:
            self.failures.pop(name, None)
            self.next_due[name] = now
        if renewed:
            self._run_log(f"CREDENTIALS_CHANGED: re-poll {','.join(renewed)}")
        return bool(renewed)

    def run_once(self) -> None:
        """One pass over the sources that are due. Never raises for a source failure."""
        self.credentials_changed(self.clock())
        for source in self.sources:
            if self.stop_requested():
                return
            now = self.clock()
            if self.config.in_quiet_window(now):
                self.stats["skipped_quiet"] += 1
                return                      # re-check the window before EVERY source
            if source.name in self.disabled:
                continue
            due = self.next_due.get(source.name)
            catch_up = self._catch_up_budget(source, now)
            # Pre-brief catch-up ignores the interval, but never a failure backoff.
            if due is not None and now < due and (catch_up is None or source.name in self.failures):
                continue
            cfg = self.config.sources[source.name]
            gate = getattr(source, "gate", None)
            if source.network:
                if not self.resume_network_ready(now):
                    self.stats["skipped_resume"] = self.stats.get("skipped_resume", 0) + 1
                    self.source_status[source.name] = {"state": "PAUSED", "reason": "RESUME_NETWORK_UNVERIFIED",
                                                       "at": now.isoformat()}
                    continue
                if self.config.in_network_pause(now):
                    self.stats["skipped_network_pause"] += 1
                    continue
                health, why = trading_health(self.config.trading_status_file, now)
                if health in PAUSE_STATES:
                    self.stats["skipped_health"] += 1
                    self.source_status[source.name] = {"state": "PAUSED", "reason": why,
                                                       "at": now.isoformat()}
                    continue
                if hasattr(source, "has_pending"):
                    try:
                        pending = source.has_pending(now)
                    except Exception:
                        self.source_status[source.name] = {"state": "UNAVAILABLE", "reason": "pending check failed", "at": now.isoformat()}
                        self.next_due[source.name] = now + timedelta(seconds=cfg.interval_seconds)
                        self.stats["errors"] += 1
                        continue
                    if not pending:
                        self.next_due[source.name] = now + timedelta(seconds=cfg.interval_seconds)
                        self.source_status[source.name] = {"state": "OK", "reason": "No pending articles", "at": now.isoformat(), "records": 0,
                            "next_poll_at": self.next_due[source.name].isoformat()}
                        continue
                budget = catch_up or self._budget(source)
                allowed, reason = budget.allow(now)
                if not allowed:
                    self.stats["skipped_budget"] += 1
                    self.source_status[source.name] = {"state": "BUDGET", "reason": reason,
                                                       "at": now.isoformat()}
                    continue
                budget.reserve(now)
                if gate is not None:
                    gate.arm()                  # exactly one request for this reservation
            self.next_due[source.name] = now + timedelta(seconds=cfg.interval_seconds)
            self.stats["polls"] += 1
            next_details = getattr(source, "next_feed_details", {})
            self.source_status[source.name] = {
                "state": "WORKING", "reason": None, "at": now.isoformat(),
                "next_poll_at": self.next_due[source.name].isoformat(), **next_details,
            }
            self._status("RUNNING")
            try:
                records = source.poll(now)
                state, reason = "OK", None
                self.failures.pop(source.name, None)
            except Exception as error:      # adapter failure: record it, carry on
                kind = getattr(error, "kind", None)
                detail = {"error_type": type(error).__name__}
                if kind:
                    detail["error_kind"] = kind
                records = [make_record(source.name, f"status:{now.isoformat()}", detail,
                                       observed_at=now, collected_at=now, status="UNAVAILABLE",
                                       collection_mode="LIVE", provenance={"method": "collector"})]
                state, reason = "UNAVAILABLE", kind or type(error).__name__
                self.stats["errors"] += 1
                if isinstance(error, SchemaMismatch):
                    # Unexpected provider shape: stop this source for the run; no guessing.
                    self.disabled[source.name] = str(error)[:300]
                    state = "DISABLED_SCHEMA"
                count = self.failures.get(source.name, 0) + 1
                self.failures[source.name] = count
                delay = min(timedelta(seconds=cfg.interval_seconds * 2 ** min(count, 6)),
                            NETWORK_BACKOFF_MAX if kind == "NETWORK" else MAX_BACKOFF)
                self.next_due[source.name] = now + max(delay, timedelta(seconds=cfg.interval_seconds))
            finally:
                if gate is not None:
                    gate.disarm()               # an unused reservation never carries over
            details = getattr(source, "status_details", {})
            if len(records) > MAX_RECORDS_PER_POLL:
                self.stats["truncated"] += len(records) - MAX_RECORDS_PER_POLL
                records = records[:MAX_RECORDS_PER_POLL]
            for record in records:
                try:
                    if self.store.append(record, now=self.clock()):
                        self.stats["written"] += 1
                    else:
                        self.stats["duplicates"] += 1
                except QuietWindowError:
                    self.stats["skipped_quiet"] += 1
                    # Not written; due time is reset so the poll repeats after the window.
                    self.next_due.pop(source.name, None)
                    return
            self.source_status[source.name] = {"state": state, "reason": reason,
                                               "at": now.isoformat(), "records": len(records),
                                               "next_poll_at": self.next_due[source.name].isoformat(),
                                               **({"mode": "CATCH_UP"} if catch_up else {}), **details}

    def _sleep_until_quiet_ends(self, now: datetime) -> None:
        end = datetime.combine(now.date(), self.config.quiet_end, now.tzinfo) + timedelta(seconds=1)
        while not self.stop_requested() and self.clock() < end:
            self._sleep(min(MAX_SLEEP_SECONDS, max(0.5, (end - self.clock()).total_seconds())))

    def run(self, max_cycles: int | None = None) -> int:
        """Main loop. Returns 0 on a clean stop, 1 if another collector holds the lock."""
        if not self.lock.acquire():
            return 1
        self.started_at = self.clock()
        try:
            self._run_log("START")
            self._status("RUNNING")
            last_loop = None
            while not self.stop_requested():
                now = self.clock()
                if last_loop is not None and (now - last_loop).total_seconds() > RESUME_GAP_SECONDS:
                    self.on_resume(now, (now - last_loop).total_seconds())
                last_loop = now
                if self.config.in_quiet_window(now):
                    self.stats["skipped_quiet"] += 1
                    self._sleep_until_quiet_ends(now)
                    continue
                try:
                    self.run_once()
                except Exception as error:
                    # Anything outside a source's own poll (budget file, store, health
                    # read) used to escape and end the process silently under pythonw.
                    # Record the traceback and keep collecting.
                    self.stats["errors"] += 1
                    self._crash_log(error)
                self.cycles += 1
                self._status("RUNNING")
                if max_cycles is not None and self.cycles >= max_cycles:
                    break
                self._sleep(min(MAX_SLEEP_SECONDS, self.config.poll_interval_seconds))
            return 0
        finally:
            try:
                self._status("STOPPED")
                self._run_log("STOP")
            finally:
                self.lock.release()

    def on_resume(self, now: datetime, gap_seconds: float) -> None:
        """Re-poll after grace AND verified reachability; failures remain until a
        successful source poll. An overdue source cannot bypass the resume gate."""
        soon = now + RESUME_GRACE
        self._resume_until, self._probe_after = soon, soon
        self._resume_verified = False
        for source in self.sources:
            if not source.network:
                continue
            self.next_due[source.name] = soon
        self.stats["resumes"] = self.stats.get("resumes", 0) + 1
        self._run_log(f"RESUME after {gap_seconds:.0f}s")

    def resume_network_ready(self, now):
        if getattr(self, "_resume_verified", True):
            return True
        if now < self._resume_until or now < self._probe_after:
            return False
        self._probe_after = now + timedelta(seconds=30)
        if not self.connectivity_probe():
            return False
        self._resume_verified = True
        self._run_log("RESUME_NETWORK_REACHABLE: source health awaits successful polls")
        return True

    def _crash_log(self, error: BaseException) -> None:
        """Traceback of an unexpected cycle failure to collector_errors.log. Our read
        errors carry only a kind, and request headers are never in a traceback."""
        import traceback
        try:
            with open(self.root / "collector_errors.log", "a", encoding="utf-8") as handle:
                handle.write(f"--- {self.clock().isoformat()} pid {os.getpid()}\n")
                handle.write("".join(traceback.format_exception(type(error), error, error.__traceback__))[-4000:])
        except OSError:
            pass

    def _run_log(self, event: str) -> None:
        """One line per collector start/stop, so restarts are countable. Skipped in the quiet window."""
        now = self.clock()
        if self.config.in_quiet_window(now):
            return
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"event": event, "at": now.isoformat(), "pid": os.getpid(),
                           "stats": self.stats if event == "STOP" else None,
                           # Own CPU time, to show the collector's load next to the trading session.
                           "cpu_seconds": round(time.process_time(), 2) if event == "STOP" else None})
        with open(self.root / "collector_runs.jsonl", "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
