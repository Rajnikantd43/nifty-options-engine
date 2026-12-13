"""Replay a saved day through the SAME engine that ran live.

There is no separate strategy implementation for historical testing. This module
only reads CSV rows back into domain objects and feeds them to
`AnalysisEngine.run_cycle()` — the identical indicator, structure, option,
signal, risk and exit code paths that live analysis uses.

No look-ahead, enforced structurally:

* Candles are replayed in chronological order and each cycle is given only the
  bars whose start is strictly before the bar being evaluated's close.
* The option chain used for a cycle is the newest read **at or before** that
  cycle's timestamp. A later chain read is never visible.
* The engine's `now` is the candle's close time, so session and risk time checks
  behave exactly as they did live.
"""

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Sequence

from app.alerts.console import ConsoleNotifier
from app.alerts.manager import AlertManager, AlertState
from app.analysis import ai_analyzer
from app.config.settings import Settings, AIConfig
from app.engine.analysis_engine import AnalysisEngine, CycleInputs
from app.market_data.data_health import HealthMonitor
from app.market_data.models import (
    Candle, CycleResult, FeedState, HealthReport, OptionChainSnapshot, OptionLeg,
    OptionStrike, OptionType, SystemHealth,
)
from app.risk.risk_engine import DayState, RiskEngine
from app.storage.csv_store import CsvStore
from app.utils.logging import get_logger
from app.utils.time_utils import candle_close_time, parse_iso

LOGGER = get_logger("replay")


def _float(text: str | None) -> float | None:
    if text is None or text == "":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return None if value != value else value


def _int(text: str | None) -> int | None:
    value = _float(text)
    return None if value is None else int(value)


def _time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return parse_iso(text)
    except Exception:
        return None


def load_candles(store: CsvStore, interval_minutes: int) -> list[Candle]:
    """Read candles back, keeping only closed bars."""
    name = "candles_1m.csv" if interval_minutes == 1 else "candles_5m.csv"
    result: list[Candle] = []
    for row in store.read(name):
        start = _time(row.get("timestamp"))
        open_ = _float(row.get("open"))
        high = _float(row.get("high"))
        low = _float(row.get("low"))
        close = _float(row.get("close"))
        if start is None or None in (open_, high, low, close):
            continue
        if row.get("closed") == "false":
            continue
        result.append(Candle(
            instrument_key=row.get("instrument_key") or "",
            start=start,
            interval_minutes=_int(row.get("interval_minutes")) or interval_minutes,
            open=open_, high=high, low=low, close=close,
            volume=_int(row.get("volume")) or 0,
            turnover=_float(row.get("turnover")) or 0.0,
            tick_count=_int(row.get("tick_count")) or 0,
            closed=True,
        ))
    unique = {(c.instrument_key, c.start): c for c in result}
    return sorted(unique.values(), key=lambda candle: candle.start)


def _leg(row: dict[str, str], prefix: str, option_type: OptionType) -> OptionLeg | None:
    key = row.get(f"{prefix}_instrument_key")
    if not key:
        return None
    return OptionLeg(
        instrument_key=key, option_type=option_type,
        last_price=_float(row.get(f"{prefix}_ltp")),
        open_interest=_float(row.get(f"{prefix}_oi")),
        previous_open_interest=_float(row.get(f"{prefix}_prev_oi")),
        volume=_int(row.get(f"{prefix}_volume")),
        bid_price=_float(row.get(f"{prefix}_bid")),
        ask_price=_float(row.get(f"{prefix}_ask")),
        implied_volatility=_float(row.get(f"{prefix}_iv")),
        delta=_float(row.get(f"{prefix}_delta")),
        gamma=_float(row.get(f"{prefix}_gamma")),
        theta=_float(row.get(f"{prefix}_theta")),
        vega=_float(row.get(f"{prefix}_vega")),
    )


def load_option_chains(store: CsvStore,
                       underlying_key: str) -> list[OptionChainSnapshot]:
    """Group option_chain.csv rows into one snapshot per read timestamp."""
    grouped: dict[datetime, list[dict[str, str]]] = {}
    for row in store.read("option_chain.csv"):
        stamp = _time(row.get("timestamp"))
        if stamp is not None:
            grouped.setdefault(stamp, []).append(row)

    snapshots: list[OptionChainSnapshot] = []
    for stamp in sorted(grouped):
        rows = grouped[stamp]
        strikes: list[OptionStrike] = []
        spot: float | None = None
        expiry = ""
        for row in rows:
            strike = _float(row.get("strike"))
            if strike is None:
                continue
            spot = spot if spot is not None else _float(row.get("spot"))
            expiry = expiry or (row.get("expiry") or "")
            strikes.append(OptionStrike(
                strike=strike, expiry=row.get("expiry") or expiry,
                call=_leg(row, "ce", OptionType.CE),
                put=_leg(row, "pe", OptionType.PE)))
        strikes.sort(key=lambda item: item.strike)
        snapshots.append(OptionChainSnapshot(
            underlying_key=underlying_key, expiry=expiry, fetched_at=stamp,
            spot=spot, strikes=tuple(strikes)))
    return snapshots


def load_vix_series(store: CsvStore) -> list[tuple[datetime, float, float | None, float | None]]:
    """VIX readings recorded in the snapshot rows, for replay of volatility."""
    series: list[tuple[datetime, float, float | None, float | None]] = []
    for row in store.read("market_snapshots.csv"):
        stamp = _time(row.get("timestamp"))
        vix = _float(row.get("vix"))
        if stamp is not None and vix is not None:
            series.append((stamp, vix, _float(row.get("vix_change")),
                           _float(row.get("vix_change_percent"))))
    return sorted(series, key=lambda item: item[0])


@dataclass
class ReplayResult:
    day: date
    cycles: list[CycleResult]
    candles_replayed: int
    chains_replayed: int
    warnings: tuple[str, ...] = ()

    @property
    def decisions(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for cycle in self.cycles:
            key = str(cycle.decision)
            counts[key] = counts.get(key, 0) + 1
        return counts


class ReplayEngine:
    """Feeds a saved day back through the production analysis engine."""

    def __init__(self, settings: Settings, day: date,
                 alerts: AlertManager | None = None,
                 journal=None, analyzer=None) -> None:
        self.settings = settings
        self.day = day
        self.store = CsvStore(settings, day)
        self.alerts = alerts if alerts is not None else AlertManager(
            settings, [ConsoleNotifier()], AlertState())
        self.journal = journal
        self.analyzer = analyzer if analyzer is not None else ai_analyzer.DisabledAnalyzer()
        self.monitor = HealthMonitor(settings)

    def _chain_at(self, chains: Sequence[OptionChainSnapshot],
                  moment: datetime) -> OptionChainSnapshot | None:
        """Newest chain read at or before `moment`. Never a later one."""
        chosen: OptionChainSnapshot | None = None
        for chain in chains:
            if chain.fetched_at <= moment:
                chosen = chain
            else:
                break
        return chosen

    def _vix_at(self, series, moment: datetime):
        chosen = None
        for entry in series:
            if entry[0] <= moment:
                chosen = entry
            else:
                break
        if chosen is None:
            return None, None, None
        return chosen[1], chosen[2], chosen[3]

    def run(self, quiet: bool = True) -> ReplayResult:
        """Replay the whole day. Returns every cycle result."""
        interval = self.settings.strategy.analysis_interval_minutes
        candles = load_candles(self.store, interval)
        chains = load_option_chains(self.store,
                                    self.settings.instruments.underlying_key)
        vix_series = load_vix_series(self.store)
        warnings: list[str] = []
        recorded = self.store.read("decision_inputs.csv")
        if recorded:
            return self._run_recorded(recorded, candles, quiet)
        warnings.append("Legacy session: exact decision inputs and warm-up may be missing; replay is approximate")

        if not candles:
            warnings.append(f"no {interval}-minute candles found for {self.day}")
            return ReplayResult(self.day, [], 0, len(chains), tuple(warnings))
        if not chains:
            warnings.append("no option chain history found; option evidence will be "
                            "neutral throughout")

        risk_engine = RiskEngine(self.settings, DayState(day=self.day))
        engine = AnalysisEngine(
            settings=self.settings, risk_engine=risk_engine, alerts=self.alerts,
            journal=self.journal, analyzer=self.analyzer, registry=None)

        results: list[CycleResult] = []
        warmup = self.settings.strategy.warmup_candles_needed()

        for index, candle in enumerate(candles):
            # Only bars up to and including this one exist at this point in time.
            history = candles[:index + 1]
            if candle.start.date() != self.day:
                continue  # Prior-session candles warm indicators, never create trades.
            closed_at = candle_close_time(candle.start, candle.interval_minutes)
            chain = self._chain_at(chains, closed_at)
            vix, vix_change, vix_percent = self._vix_at(vix_series, closed_at)

            indicators_ready = len(history) >= warmup
            vix_stamp = next((item[0] for item in reversed(vix_series) if item[0] <= closed_at), None)
            health = self.monitor.report(
                feed_state=FeedState.CONNECTED,
                underlying_updated_at=closed_at,
                option_chain_updated_at=chain.fetched_at if chain else None,
                vix_updated_at=vix_stamp,
                last_closed_candle=candle,
                indicators_ready=indicators_ready,
                market_open=(closed_at.weekday() < 5 and
                             self.settings.risk.market_open_time <= closed_at.time()
                             < self.settings.risk.market_close_time),
                reference=closed_at,
            )
            if health.vix_age_seconds > self.settings.feed.vix_stale_seconds:
                vix = vix_change = vix_percent = None

            inputs = CycleInputs(
                closed_candles=history, spot=candle.close, option_chain=chain,
                health=health, vix=vix, vix_change=vix_change,
                vix_change_percent=vix_percent,
                expiry=chain.expiry if chain else None, now=closed_at,
            )
            result = engine.run_cycle(inputs)
            results.append(result)
            if not quiet:
                print(f"{closed_at:%H:%M} | NIFTY {candle.close:,.0f} | "
                      f"{result.decision} | call {result.signal.bullish_score:.1f} "
                      f"/ put {result.signal.bearish_score:.1f}")

        # Close anything left open, exactly as the live session would.
        if engine.position is not None and engine.position.is_open and results:
            engine.force_close(results[-1].snapshot)

        return ReplayResult(self.day, results, len(candles), len(chains),
                            tuple(warnings))

    def _run_recorded(self, rows, candles, quiet):
        from app.replay.recorded_inputs import decode
        results = []
        warnings = ["Replay uses recorded inputs, parameters and AI reviews; no provider calls are made."]
        warnings.append("Replay runs current engine code, not an archived historical binary; equivalence requires comparison with recorded decisions. Intracycle exits are not included in scheduled cycle counts.")
        updates = sorted(self.store.read("position_updates.csv"), key=lambda row: row.get("timestamp") or "")
        # Process shutdown is an external event, not a candle-derived decision.
        # Replay its recorded observation at its original time, never infer a fill.
        closures = {}
        for row in self.store.read("paper_trades.csv"):
            if row.get("status") == "CLOSED" and row.get("exit_reason") == "END_OF_DAY_EXIT":
                closures[row["position_id"]] = {
                    "timestamp": row["closed_at"], "spot": row["exit_spot"],
                    "premium": row["exit_premium"], "shutdown_position": row["position_id"]}
        updates.extend(closures.values())
        updates.sort(key=lambda row: row.get("timestamp") or "")
        update_index = 0
        risk = RiskEngine(self.settings, DayState(day=self.day))
        engine = AnalysisEngine(self.settings, risk, self.alerts, journal=None)
        def apply_observation(update):
            stamp, spot = _time(update.get("timestamp")), _float(update.get("spot"))
            if stamp is None or spot is None:
                return
            premium = _float(update.get("premium"))
            if "shutdown_position" in update:
                if engine.position is not None and engine.position.position_id == update["shutdown_position"]:
                    snapshot = replace(engine.last_snapshot, timestamp=stamp, spot=spot)
                    engine.force_close(snapshot, premium_override=premium)
            else:
                engine.monitor_price(stamp, spot, premium)
        seen = set()
        for row in rows:
            if row.get("timestamp") in seen:
                continue
            seen.add(row.get("timestamp"))
            try:
                inputs, settings, lot, ai, ai_enabled = decode(row["input_json"], self.settings, candles)
                settings = replace(settings, ai=_RecordedAIConfig(enabled=ai_enabled, required=settings.ai.required))
                engine.settings = risk.settings = self.alerts.settings = settings
                risk.lot_size_override = lot
                engine.analyzer = _RecordedAnalyzer(ai)
                while update_index < len(updates):
                    update = updates[update_index]
                    stamp = _time(update.get("timestamp"))
                    cutoff = inputs.now
                    if cutoff is not None and "shutdown_position" in update:
                        # Trade CSV timestamps have second precision; a close in
                        # the entry's second must run after that entry cycle.
                        cutoff = cutoff.replace(microsecond=0)
                    if stamp is not None and cutoff is not None and stamp >= cutoff:
                        break
                    update_index += 1
                    apply_observation(update)
                result = engine.run_cycle(inputs)
                results.append(result)
                if not quiet:
                    print(f"{result.snapshot.timestamp:%H:%M} | {result.decision}")
            except (ValueError, KeyError, TypeError):
                warnings.append("Corrupt/incomplete recorded inputs; replay stopped without guessing")
                break
        for update in updates[update_index:]:
            apply_observation(update)
        return ReplayResult(self.day, results, len(candles),
                            sum(r.snapshot.option_chain is not None for r in results), tuple(warnings))


@dataclass(frozen=True)
class _RecordedAIConfig(AIConfig):
    def is_active(self):
        return self.enabled


class _RecordedAnalyzer:
    def __init__(self, decision):
        self.decision = decision

    def available(self):
        return self.decision.available

    def analyse(self, snapshot, signal):
        return self.decision


def available_days(settings: Settings) -> list[date]:
    """Dates with a data directory, newest last."""
    root = settings.storage.data_path()
    if not root.exists():
        return []
    days: list[date] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            days.append(date.fromisoformat(child.name))
        except ValueError:
            continue
    return sorted(days)
