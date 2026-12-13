"""Append-only daily CSV files under `data/YYYY-MM-DD/`.

Durability properties, and why each matters:

* **Stable headers.** Each file's header is declared once as a constant. A
  reader written today keeps working tomorrow, and a restart mid-session never
  produces a file with two different header rows.
* **Header written once, atomically.** A new file is created with
  `open(..., "x")` so two processes racing to create it cannot both write a
  header.
* **Append with flush.** Every row is flushed immediately, so a crash loses at
  most the row in flight rather than the session's buffer.
* **Schema drift is detected, not ignored.** If an existing file's header does
  not match the current one, the writer refuses that file and logs it rather
  than appending misaligned columns into it.
* **Write failures never stop analysis.** Every method returns a bool. A full
  or read-only disk degrades persistence and is reported by the health monitor.
* **Transient locks are retried, and health recovers.** On Windows, OneDrive,
  antivirus and indexers briefly lock files they are syncing or scanning. A
  write that hits such a lock is retried with a short backoff. Health is judged
  on `consecutive_failures`, which resets on the next successful write, not on
  the lifetime `write_failures` count — one blip must not block signals for the
  rest of the day. Only a genuine schema mismatch rejects a file permanently.

`csv.writer` with `newline=""` is used throughout, which is required on Windows
to avoid blank lines between rows.
"""

import csv
import io
import os
import time
from datetime import date
from pathlib import Path
from typing import Iterable, Sequence

from app.config.settings import Settings
from app.utils.logging import get_logger
from app.utils.time_utils import isoformat, trading_date

LOGGER = get_logger("csv")

# Backoff between attempts when a write hits a transient OS lock. Total worst
# case is under two seconds, well inside a five-minute analysis cycle. A module
# attribute so tests can replace the sleeper and never wait on real time.
RETRY_DELAYS_SECONDS = (0.25, 0.5, 1.0)
_sleep = time.sleep


# ------------------------------------------------------------------- schemas

CANDLE_HEADER = ("timestamp", "instrument_key", "interval_minutes", "open", "high",
                 "low", "close", "volume", "turnover", "tick_count", "closed")

OPTION_CHAIN_HEADER = (
    "timestamp", "expiry", "spot", "strike",
    "ce_instrument_key", "ce_ltp", "ce_oi", "ce_prev_oi", "ce_oi_change",
    "ce_volume", "ce_bid", "ce_ask", "ce_spread", "ce_spread_percent",
    "ce_iv", "ce_delta", "ce_gamma", "ce_theta", "ce_vega",
    "pe_instrument_key", "pe_ltp", "pe_oi", "pe_prev_oi", "pe_oi_change",
    "pe_volume", "pe_bid", "pe_ask", "pe_spread", "pe_spread_percent",
    "pe_iv", "pe_delta", "pe_gamma", "pe_theta", "pe_vega",
)

SNAPSHOT_HEADER = (
    "timestamp", "candle_start", "spot", "regime", "structure",
    "ema_fast", "ema_mid", "ema_slow", "vwap", "vwap_volume_weighted",
    "rsi", "macd", "macd_signal", "macd_histogram", "atr",
    "day_open", "day_high", "day_low",
    "previous_day_high", "previous_day_low", "previous_day_close",
    "opening_range_high", "opening_range_low",
    "distance_from_vwap", "distance_from_vwap_atr", "relative_volume",
    "swing_high", "swing_low", "range_high", "range_low",
    "failed_breakout", "retest", "consolidating",
    "nearest_support", "nearest_support_source",
    "nearest_resistance", "nearest_resistance_source",
    "vix", "vix_change", "vix_change_percent", "volatility_band",
    "expiry", "atm_strike", "total_call_oi", "total_put_oi", "pcr_oi",
    "call_oi_change", "put_oi_change", "pcr_oi_change",
    "max_call_oi_strike", "max_put_oi_strike",
    "max_call_oi_addition", "max_put_oi_addition",
    "call_resistance", "put_support", "atm_iv", "atm_straddle",
    "call_oi_reading", "put_oi_reading", "option_bias",
    "indicators_ready", "feed_state", "system_health",
    "candles_used", "signal_state",
)

SIGNAL_HEADER = (
    "timestamp", "candle_start", "spot", "regime", "structure",
    "bullish_score", "bearish_score", "candidate", "ai_decision", "ai_confidence",
    "final_decision", "confidence",
    "supporting_evidence", "conflicting_evidence",
    "support", "resistance",
    "selected_contract", "strike", "option_type", "contract_ltp",
    "entry_zone_low", "entry_zone_high", "invalidation", "stop",
    "target1", "target2", "reward_risk",
    "risk_decision", "risk_reasons", "lots", "quantity",
    "alert_sent", "notes",
)

AI_HEADER = ("timestamp", "candidate", "decision", "confidence", "valid",
             "available", "error", "latency_seconds", "supporting_reasons",
             "conflicting_reasons", "risk_flags", "invalidation_conditions")

ALERT_HEADER = ("timestamp", "kind", "direction", "instrument_key", "strike",
                "option_type", "premium", "spot", "channels", "delivered",
                "failed_channels", "subject")

PAPER_TRADE_HEADER = (
    "position_id", "direction", "opened_at", "closed_at",
    "instrument_key", "trading_symbol", "expiry", "strike", "option_type",
    "entry_spot", "exit_spot", "entry_premium", "exit_premium",
    "quantity", "lots", "stop", "target1", "target2", "stop_premium",
    "exit_reason", "partial_pnl", "realised_pnl", "total_pnl", "charges",
    "highest_premium", "highest_spot", "lowest_spot",
    "confidence", "thesis", "status",
)

SYSTEM_EVENT_HEADER = ("timestamp", "level", "component", "event", "detail")

PERFORMANCE_HEADER = (
    "date", "analysis_cycles", "call_candidates", "put_candidates",
    "no_trade_decisions", "signals_blocked", "alerts_sent", "paper_trades",
    "wins", "losses", "gross_pnl", "net_pnl", "win_rate",
    "average_win", "average_loss", "profit_factor", "expectancy",
    "max_drawdown", "best_trade", "worst_trade", "notes",
)

BLOCKED_OUTCOME_HEADER = (
    "decided_at", "direction", "instrument_key", "strike", "stage", "reason",
    "entry_premium", "premium_after_15m", "premium_after_30m", "premium_after_60m",
    "best_premium", "worst_premium", "outcome", "exit_at", "exit_premium",
    "lot_size", "net_per_lot",
)

S3_FORWARD_HEADER = (
    "recorded_at", "day", "rules_version", "protocol_version", "status", "reason",
    "direction", "gap_pct", "entry_time", "fill_lag_seconds", "entry_index", "stop",
    "target", "risk_points", "expiry", "strike", "option_type", "instrument_key",
    "lot_size", "entry_ltp", "entry_bid", "entry_ask", "entry_fill", "exit_time",
    "exit_reason", "exit_index", "exit_ltp", "exit_bid", "exit_ask", "exit_fill",
    "pricing_delay_min", "exit_quality", "missing_bars", "gross", "charges", "net",
    "ref_official_close", "ref_last_trade_close",
)

FILES: dict[str, tuple[str, ...]] = {
    "decision_inputs.csv": ("timestamp", "input_json"),
    "position_updates.csv": ("timestamp", "spot", "premium"),
    "position_state.csv": ("position_id", "state_json"),
    "candles_1m.csv": CANDLE_HEADER,
    "candles_5m.csv": CANDLE_HEADER,
    "option_chain.csv": OPTION_CHAIN_HEADER,
    "market_snapshots.csv": SNAPSHOT_HEADER,
    "signals.csv": SIGNAL_HEADER,
    "ai_decisions.csv": AI_HEADER,
    "alerts.csv": ALERT_HEADER,
    "paper_trades.csv": PAPER_TRADE_HEADER,
    "system_events.csv": SYSTEM_EVENT_HEADER,
    "performance.csv": PERFORMANCE_HEADER,
    "blocked_outcomes.csv": BLOCKED_OUTCOME_HEADER,
    "s3_forward.csv": S3_FORWARD_HEADER,
    "s3ltp_forward.csv": S3_FORWARD_HEADER,
}


def _format(value: object) -> str:
    """Render one cell. `None` becomes an empty string, never 0."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value != value:
            return ""
        return f"{value:.6f}".rstrip("0").rstrip(".")
    if isinstance(value, (list, tuple)):
        return " | ".join(str(item) for item in value if item is not None)
    return str(value)


class CsvStore:
    """One day's directory of CSV files."""

    def __init__(self, settings: Settings, day: date | None = None) -> None:
        self.settings = settings
        self.day = day if day is not None else trading_date()
        self.root = settings.storage.data_path() / self.day.isoformat()
        # Files with a genuinely incompatible header. Never a transient error.
        self._rejected: set[str] = set()
        # Lifetime count, for diagnostics only.
        self.write_failures = 0
        # Failures since the last successful write. This is what health uses.
        self.consecutive_failures = 0
        self.rows_written = 0
        self._verified_headers = {}

    @staticmethod
    def _fingerprint(stat):
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns)

    @property
    def recently_healthy(self) -> bool:
        """True unless the most recent write attempt(s) failed."""
        return self.consecutive_failures == 0

    def _record_failure(self) -> None:
        self.write_failures += 1
        self.consecutive_failures += 1

    def _record_success(self) -> None:
        if self.consecutive_failures:
            LOGGER.info("CSV writes recovered after %d failed attempt(s)",
                        self.consecutive_failures)
        self.consecutive_failures = 0

    @staticmethod
    def _with_retries(action, describe: str):
        """Run `action`, retrying OSError with backoff. Re-raises the last one."""
        last: OSError | None = None
        for attempt, delay in enumerate((0.0,) + RETRY_DELAYS_SECONDS):
            if delay:
                _sleep(delay)
            try:
                return action()
            except OSError as error:
                last = error
                if attempt < len(RETRY_DELAYS_SECONDS):
                    LOGGER.debug("%s hit %s; retrying", describe, type(error).__name__)
        assert last is not None
        raise last

    # ------------------------------------------------------------------ setup

    def ensure_ready(self) -> bool:
        """Create the day directory and every file's header. Returns success."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            LOGGER.error("Cannot create data directory: %s", type(error).__name__)
            return False
        ok = True
        for name in FILES:
            ok = self._ensure_header(name) and ok
        return ok

    def path(self, name: str) -> Path:
        return self.root / name

    def _ensure_header(self, name: str) -> bool:
        header = FILES[name]
        target = self.path(name)
        if target.exists():
            try:
                if self._verified_headers.get(name) == self._fingerprint(target.stat()):
                    return True
            except OSError:
                self._record_failure()
                return False
            return self._verify_header(name, header)

        def create() -> None:
            # "x" fails if another process created it first, which is the point.
            with open(target, "x", newline="", encoding="utf-8") as handle:
                csv.writer(handle).writerow(header)

        try:
            self._with_retries(create, f"creating {name}")
            return True
        except FileExistsError:
            return self._verify_header(name, header)
        except OSError as error:
            # Not added to _rejected: the next cycle should try again.
            LOGGER.error("Cannot create %s: %s", name, type(error).__name__)
            self._record_failure()
            return False

    def _verify_header(self, name: str, header: Sequence[str]) -> bool:
        """Refuse a file whose header does not match the current schema."""
        def read_header() -> list[str]:
            with open(self.path(name), "r", newline="", encoding="utf-8") as handle:
                row = next(csv.reader(handle), [])
                if tuple(row) == tuple(header):
                    self._verified_headers[name] = self._fingerprint(os.fstat(handle.fileno()))
                return row

        try:
            existing = self._with_retries(read_header, f"reading {name}")
        except OSError as error:
            # A lock during a sync is not a schema problem. Do not reject the
            # file permanently; report this attempt as failed and move on.
            LOGGER.error("Cannot read %s header: %s", name, type(error).__name__)
            self._record_failure()
            return False
        if not existing:
            # A crash may leave an empty file; repair its header before appending.
            def repair() -> None:
                with open(self.path(name), "w", newline="", encoding="utf-8") as handle:
                    csv.writer(handle).writerow(header)
            try:
                self._with_retries(repair, f"repairing {name}")
                return True
            except OSError as error:
                LOGGER.error("Cannot repair %s header: %s", name, type(error).__name__)
                self._record_failure()
                return False
        if existing and tuple(existing) != tuple(header):
            LOGGER.error("%s has an unexpected header; refusing to append to it", name)
            self._rejected.add(name)
            return False
        return True

    def writable(self) -> bool:
        """Health check: can we actually write to the data directory?"""
        def probe_once() -> None:
            self.root.mkdir(parents=True, exist_ok=True)
            probe = self.root / ".write-probe"
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.replace(probe, probe)      # no-op that still requires write access
            probe.unlink(missing_ok=True)

        try:
            self._with_retries(probe_once, "write probe")
            return True
        except OSError:
            return False

    # ----------------------------------------------------------------- writing

    def append(self, name: str, rows: Iterable[Sequence[object]]) -> bool:
        """Append rows. Never raises; returns False when the write failed."""
        if name in self._rejected:
            return False
        if name not in FILES:
            LOGGER.error("Unknown CSV file requested: %s", name)
            return False

        batch = [tuple(_format(cell) for cell in row) for row in rows]
        if not batch:
            return True

        expected = len(FILES[name])
        for row in batch:
            if len(row) != expected:
                LOGGER.error("%s row has %d columns, expected %d; row dropped",
                             name, len(row), expected)
                return False

        if not self._ensure_header(name):
            return False

        # Only the open is retried. Sync and scan locks fail at open(); once the
        # handle is ours, the rows are written exactly once, so a retry can
        # never append the same rows twice.
        def open_for_append():
            return open(self.path(name), "a", newline="", encoding="utf-8")

        try:
            handle = self._with_retries(open_for_append, f"opening {name}")
            with handle:
                csv.writer(handle).writerows(batch)
                handle.flush()
                os.fsync(handle.fileno())
                self._verified_headers[name] = self._fingerprint(os.fstat(handle.fileno()))
        except OSError as error:
            self._record_failure()
            LOGGER.error("Failed to append to %s after %d attempts: %s", name,
                         len(RETRY_DELAYS_SECONDS) + 1, type(error).__name__)
            return False
        self._record_success()
        self.rows_written += len(batch)
        return True

    def append_one(self, name: str, row: Sequence[object]) -> bool:
        return self.append(name, [row])

    # ----------------------------------------------------------------- reading

    def read(self, name: str) -> list[dict[str, str]]:
        """Read a file back as dictionaries. Missing file means no rows."""
        target = self.path(name)
        if not target.exists():
            return []
        try:
            with open(target, "r", newline="", encoding="utf-8") as handle:
                return [row for row in csv.DictReader(handle)]
        except OSError as error:
            LOGGER.error("Cannot read %s: %s", name, type(error).__name__)
            return []

    def row_count(self, name: str) -> int:
        return len(self.read(name))

    # ------------------------------------------------------------------ events

    def log_event(self, level: str, component: str, event: str,
                  detail: str = "") -> bool:
        from app.utils.time_utils import now_ist
        return self.append_one("system_events.csv",
                               (isoformat(now_ist()), level, component, event, detail))


def format_cell(value: object) -> str:
    """Exposed for the journal, so both modules render cells identically."""
    return _format(value)


def render_row(row: Sequence[object]) -> str:
    """Render one row as a CSV line. Used by tests and diagnostics."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow([_format(cell) for cell in row])
    return buffer.getvalue()
