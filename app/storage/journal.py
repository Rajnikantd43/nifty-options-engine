"""Turn domain objects into CSV rows, and rebuild state after a restart.

The reproducibility requirement drives the snapshot row: given one row of
`market_snapshots.csv` plus the matching row of `signals.csv`, it must be
possible to answer "why did the system send a PUT alert at 11:35?" without
guessing. Every input the decision used therefore has a column.

Restart recovery reads today's files back and reconstructs:
    - the last completed analysis timestamp
    - the last signal and its direction/strike, so the duplicate guard survives
    - whether a paper position is still open
    - the day's risk counters
so a restart mid-session does not re-alert a setup that was already sent.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Sequence

from app.alerts.base import DeliveryResult
from app.alerts.manager import AlertState
from app.config.settings import Settings
from app.market_data.models import (
    AIDecision, Candidate, Candle, Confidence, CycleResult, Decision, Direction,
    ExitReason, MarketSnapshot, OptionChainSnapshot, OptionType, PaperPosition,
    SignalState,
)
from app.risk.risk_engine import DayState
from app.storage.csv_store import CsvStore, PAPER_TRADE_HEADER, format_cell
from app.utils.logging import get_logger
from app.utils.time_utils import IST, isoformat, parse_iso

LOGGER = get_logger("journal")


def candle_row(candle: Candle) -> tuple[object, ...]:
    return (
        isoformat(candle.start), candle.instrument_key, candle.interval_minutes,
        candle.open, candle.high, candle.low, candle.close,
        candle.volume, candle.turnover, candle.tick_count, candle.closed,
    )


def option_chain_rows(chain: OptionChainSnapshot) -> list[tuple[object, ...]]:
    """One row per strike, both legs side by side."""
    stamp = isoformat(chain.fetched_at)
    rows: list[tuple[object, ...]] = []
    for item in chain.strikes:
        call, put = item.call, item.put
        rows.append((
            stamp, chain.expiry, chain.spot, item.strike,
            call.instrument_key if call else None,
            call.last_price if call else None,
            call.open_interest if call else None,
            call.previous_open_interest if call else None,
            call.oi_change if call else None,
            call.volume if call else None,
            call.bid_price if call else None,
            call.ask_price if call else None,
            call.spread if call else None,
            call.spread_percent if call else None,
            call.implied_volatility if call else None,
            call.delta if call else None,
            call.gamma if call else None,
            call.theta if call else None,
            call.vega if call else None,
            put.instrument_key if put else None,
            put.last_price if put else None,
            put.open_interest if put else None,
            put.previous_open_interest if put else None,
            put.oi_change if put else None,
            put.volume if put else None,
            put.bid_price if put else None,
            put.ask_price if put else None,
            put.spread if put else None,
            put.spread_percent if put else None,
            put.implied_volatility if put else None,
            put.delta if put else None,
            put.gamma if put else None,
            put.theta if put else None,
            put.vega if put else None,
        ))
    return rows


def snapshot_row(snapshot: MarketSnapshot) -> tuple[object, ...]:
    """Everything the decision saw. The audit unit."""
    technical = snapshot.technical
    structure = snapshot.structure
    volatility = snapshot.volatility
    metrics = snapshot.option_metrics
    health = snapshot.health
    support = snapshot.levels.nearest_support(snapshot.spot)
    resistance = snapshot.levels.nearest_resistance(snapshot.spot)

    return (
        isoformat(snapshot.timestamp), isoformat(snapshot.candle_start), snapshot.spot,
        str(snapshot.regime), str(structure.structure),
        technical.ema_fast, technical.ema_mid, technical.ema_slow,
        technical.vwap, technical.vwap_volume_weighted,
        technical.rsi, technical.macd, technical.macd_signal,
        technical.macd_histogram, technical.atr,
        technical.day_open, technical.day_high, technical.day_low,
        technical.previous_day_high, technical.previous_day_low,
        technical.previous_day_close,
        technical.opening_range_high, technical.opening_range_low,
        technical.distance_from_vwap, technical.distance_from_vwap_atr,
        technical.relative_volume,
        structure.last_swing_high, structure.last_swing_low,
        structure.range_high, structure.range_low,
        structure.failed_breakout, structure.retest, structure.consolidating,
        support.price if support else None, support.source if support else None,
        resistance.price if resistance else None,
        resistance.source if resistance else None,
        volatility.vix, volatility.vix_change, volatility.vix_change_percent,
        str(volatility.band),
        snapshot.expiry, metrics.atm_strike,
        metrics.total_call_oi, metrics.total_put_oi, metrics.pcr_oi,
        metrics.total_call_oi_change, metrics.total_put_oi_change,
        metrics.pcr_oi_change,
        metrics.max_call_oi_strike, metrics.max_put_oi_strike,
        metrics.max_call_oi_addition_strike, metrics.max_put_oi_addition_strike,
        metrics.call_resistance, metrics.put_support,
        metrics.atm_iv, metrics.atm_straddle,
        str(metrics.call_oi_interpretation), str(metrics.put_oi_interpretation),
        metrics.bias,
        technical.ready, str(health.feed_state), str(health.status),
        technical.candles_used, str(snapshot.signal_state),
    )


def signal_row(result: CycleResult) -> tuple[object, ...]:
    from app.analysis import signal_engine

    snapshot, signal = result.snapshot, result.signal
    supporting, conflicting = signal_engine.supporting_and_conflicting(signal)
    support = snapshot.levels.nearest_support(snapshot.spot)
    resistance = snapshot.levels.nearest_resistance(snapshot.spot)
    contract, plan, risk = result.contract, result.plan, result.risk

    return (
        isoformat(signal.timestamp), isoformat(snapshot.candle_start), snapshot.spot,
        str(snapshot.regime), str(snapshot.structure.structure),
        signal.bullish_score, signal.bearish_score, str(signal.candidate),
        str(result.ai.decision) if result.ai.available else "",
        str(result.ai.confidence) if result.ai.raw_valid else "",
        str(result.decision), str(signal.confidence),
        supporting, conflicting,
        support.price if support else None,
        resistance.price if resistance else None,
        contract.instrument_key if contract else None,
        contract.strike if contract else None,
        str(contract.option_type) if contract else None,
        contract.last_price if contract else None,
        plan.entry_zone_low if plan else None,
        plan.entry_zone_high if plan else None,
        plan.invalidation if plan else None,
        plan.stop if plan else None,
        plan.target1 if plan else None,
        plan.target2 if plan else None,
        plan.reward_risk if plan else None,
        ("PASS" if risk and risk.approved else "BLOCKED") if risk else "",
        risk.reasons if risk else signal.blocking_reasons,
        risk.lots if risk else None,
        risk.quantity if risk else None,
        result.alert_sent, result.notes,
    )


def ai_row(timestamp: datetime, candidate: Candidate, ai: AIDecision) -> tuple[object, ...]:
    return (
        isoformat(timestamp), str(candidate), str(ai.decision), str(ai.confidence),
        ai.raw_valid, ai.available, ai.error, ai.latency_seconds,
        ai.supporting_reasons, ai.conflicting_reasons, ai.risk_flags,
        ai.invalidation_conditions,
    )


def alert_row(timestamp: datetime, kind: str, direction: str,
              instrument_key: str | None, strike: float | None,
              option_type: str | None, premium: float | None, spot: float | None,
              deliveries: Sequence[DeliveryResult], subject: str) -> tuple[object, ...]:
    attempted = [item.channel for item in deliveries]
    failed = [item.channel for item in deliveries if not item.delivered]
    return (
        isoformat(timestamp), kind, direction, instrument_key, strike, option_type,
        premium, spot, attempted, any(item.delivered for item in deliveries),
        failed, subject,
    )


def paper_trade_row(position: PaperPosition) -> tuple[object, ...]:
    contract, plan = position.contract, position.plan
    return (
        position.position_id, str(position.direction), isoformat(position.opened_at),
        isoformat(position.closed_at) if position.closed_at else None,
        contract.instrument_key, contract.trading_symbol, contract.expiry,
        contract.strike, str(contract.option_type),
        position.entry_spot, position.exit_spot,
        position.entry_premium, position.exit_premium,
        position.quantity, position.lots,
        plan.stop, plan.target1, plan.target2, position.stop_premium,
        str(position.exit_reason) if position.exit_reason else None,
        position.partial_pnl, position.realised_pnl, position.total_pnl,
        round(position.charges, 2),
        position.highest_premium, position.highest_spot, position.lowest_spot,
        str(position.confidence), position.thesis,
        "OPEN" if position.is_open else "CLOSED",
    )


class Journal:
    """Writes every artefact for one trading day."""

    def __init__(self, settings: Settings, store: CsvStore | None = None,
                 day: date | None = None) -> None:
        self.settings = settings
        self.store = store if store is not None else CsvStore(settings, day)
        self.day = self.store.day
        self.healthy = True
        self._saved_candles: dict[str, set[str]] = {}

    def prepare(self) -> bool:
        return self.store.ensure_ready()

    def write_candles(self, candles: Sequence[Candle], interval_minutes: int) -> bool:
        if not candles:
            return True
        name = "candles_1m.csv" if interval_minutes == 1 else "candles_5m.csv"
        if name not in self._saved_candles:
            self._saved_candles[name] = {row.get("timestamp", "") for row in self.store.read(name)}
        saved = self._saved_candles[name]
        pending = {isoformat(c.start): c for c in candles
                   if c.closed and isoformat(c.start) not in saved}
        ok = self.store.append(name, [candle_row(c) for c in pending.values()])
        if ok:
            saved.update(pending)
        # Health reflects the latest attempt, not the worst moment of the day:
        # a recovered write must be able to clear an earlier failure.
        self.healthy = ok
        return ok

    def write_option_chain(self, chain: OptionChainSnapshot | None) -> bool:
        if chain is None or not self.settings.storage.persist_option_chain:
            return True
        from app.options.contracts import strike_window
        from app.options.option_chain import restrict_to_window
        if chain.spot is not None:
            chain = restrict_to_window(chain, strike_window(chain.spot,
                self.settings.instruments.strike_step, self.settings.instruments.atm_strikes_each_side))
        return self.store.append("option_chain.csv", option_chain_rows(chain))

    def write_snapshot(self, snapshot: MarketSnapshot) -> bool:
        return self.store.append_one("market_snapshots.csv", snapshot_row(snapshot))

    def write_signal(self, result: CycleResult) -> bool:
        return self.store.append_one("signals.csv", signal_row(result))

    def write_ai(self, timestamp: datetime, candidate: Candidate,
                 ai: AIDecision) -> bool:
        if not ai.available:
            return True
        return self.store.append_one("ai_decisions.csv", ai_row(timestamp, candidate, ai))

    def write_alert(self, timestamp: datetime, kind: str, direction: str,
                    instrument_key: str | None, strike: float | None,
                    option_type: str | None, premium: float | None,
                    spot: float | None, deliveries: Sequence[DeliveryResult],
                    subject: str) -> bool:
        return self.store.append_one("alerts.csv", alert_row(
            timestamp, kind, direction, instrument_key, strike, option_type,
            premium, spot, deliveries, subject))

    def write_paper_trade(self, position: PaperPosition) -> bool:
        from app.storage.position_codec import encode
        state_ok = self.store.append_one("position_state.csv", (position.position_id, encode(position)))
        row_ok = self.store.append_one("paper_trades.csv", paper_trade_row(position))
        if not (state_ok and row_ok):
            LOGGER.error("Paper position %s was not fully persisted; restart "
                         "recovery may not see its latest state", position.position_id)
        self.healthy = state_ok and row_ok
        return state_ok and row_ok

    def write_event(self, level: str, component: str, event: str,
                    detail: str = "") -> bool:
        return self.store.log_event(level, component, event, detail)

    def write_performance(self, row: Sequence[object]) -> bool:
        return self.store.append_one("performance.csv", row)

    def cycle(self, result: CycleResult, new_candles: Sequence[Candle] = (),
              minute_candles: Sequence[Candle] = ()) -> None:
        """Persist everything one analysis cycle produced. Never raises."""
        try:
            outcomes = [
                self.write_candles(minute_candles, 1),
                self.write_candles(new_candles, self.settings.strategy.analysis_interval_minutes),
                self.write_option_chain(result.snapshot.option_chain),
                self.write_snapshot(result.snapshot),
                self.write_signal(result),
                self.write_ai(result.snapshot.timestamp, result.signal.candidate, result.ai),
            ]
            self.healthy = all(outcomes)
        except Exception:
            self.healthy = False
            # Persistence must never take the trading loop down with it.
            LOGGER.exception("Journal write failed for cycle %s",
                             result.snapshot.timestamp)


# ------------------------------------------------------------ restart recovery

@dataclass
class RecoveredState:
    """What a restart learned from today's CSV files."""

    day: date
    last_analysis_at: datetime | None = None
    last_candle_start: datetime | None = None
    analysis_cycles: int = 0
    alert_state: AlertState | None = None
    day_state: DayState | None = None
    open_position_id: str | None = None
    open_position: PaperPosition | None = None
    recovery_error: str = ""
    recovered: bool = False
    notes: tuple[str, ...] = ()


def _parse_optional_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return parse_iso(text)
    except Exception:
        return None


def _parse_float(text: str | None) -> float | None:
    if text is None or text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def recover(settings: Settings, store: CsvStore,
            live_unfilled: Callable[[str], bool] | None = None) -> RecoveredState:
    """Rebuild in-memory state from today's CSV files after a restart.

    The point is to avoid re-sending an alert that was already delivered before
    the crash, and to avoid resetting the day's risk counters to zero.

    live_unfilled (rc-.47): when given, a closed paper trade it reports as never
    filled for real is replayed without touching the consecutive-loss streak,
    exactly as the live engine recorded it.
    """

    def streak_counts(position_id: str) -> bool:
        if live_unfilled is None or not position_id:
            return True
        try:
            return not live_unfilled(position_id)
        except Exception:
            return True
    state = RecoveredState(day=store.day)
    notes: list[str] = []

    snapshots = store.read("market_snapshots.csv")
    if snapshots:
        state.analysis_cycles = len(snapshots)
        state.last_analysis_at = _parse_optional_iso(snapshots[-1].get("timestamp"))
        state.last_candle_start = _parse_optional_iso(snapshots[-1].get("candle_start"))
        notes.append(f"{len(snapshots)} analysis cycles already recorded today")

    alert_state = AlertState()
    alerts = store.read("alerts.csv")
    entries = [row for row in alerts if row.get("kind") == "ENTRY"]
    exits = [row for row in alerts if row.get("kind") in ("EXIT", "PARTIAL_EXIT")]
    alert_state.entry_alerts_sent = len(entries)
    alert_state.exit_alerts_sent = len(exits)

    if entries:
        last = entries[-1]
        alert_state.last_entry_alert_at = _parse_optional_iso(last.get("timestamp"))
        direction = last.get("direction") or ""
        if direction in ("CALL", "PUT"):
            alert_state.last_entry_direction = Direction(direction)
        alert_state.last_entry_strike = _parse_float(last.get("strike"))
        notes.append(f"last entry alert was a {direction} at "
                     f"{last.get('timestamp', 'unknown time')}")

    trades = store.read("paper_trades.csv")
    # A position can appear several times (opened, then closed). The newest row
    # for a position id wins.
    latest: dict[str, dict[str, str]] = {}
    for row in trades:
        key = row.get("position_id") or ""
        if key:
            latest[key] = row

    day_state = DayState(day=store.day)
    open_position: str | None = None
    for key, row in latest.items():
        if row.get("status") == "OPEN":
            open_position = key
            continue
        day_state.trades_taken += 1
        pnl = _parse_float(row.get("total_pnl")) or 0.0
        day_state.realised_pnl += pnl
        closed_at = _parse_optional_iso(row.get("closed_at"))
        if not streak_counts(key):
            continue
        if pnl < 0:
            day_state.consecutive_losses += 1
            if closed_at is not None:
                day_state.last_loss_at = closed_at
        else:
            day_state.consecutive_losses = 0

    if open_position:
        alert_state.signal_state = (
            SignalState.CALL_ACTIVE
            if latest[open_position].get("direction") == "CALL"
            else SignalState.PUT_ACTIVE)
        notes.append(f"paper position {open_position} was still open")
    elif alert_state.entry_alerts_sent and not open_position:
        alert_state.signal_state = SignalState.FLAT

    if day_state.trades_taken:
        notes.append(f"{day_state.trades_taken} paper trade(s) already closed today, "
                     f"realised {day_state.realised_pnl:,.0f}")

    state.alert_state = alert_state
    state.day_state = day_state
    state.open_position_id = open_position
    from app.storage.position_codec import decode
    saved_positions: dict[str, PaperPosition] = {}
    try:
        for row in store.read("position_state.csv"):
            position = decode(row["state_json"])
            saved_positions[position.position_id] = position
        for key, position in saved_positions.items():
            latest[key] = dict(zip(PAPER_TRADE_HEADER, map(format_cell, paper_trade_row(position))))
        # The complete state is written first. It wins if a crash interrupted
        # the human-readable trade-row append, including a just-completed exit.
        restored_day = DayState(day=store.day)
        closed_rows = sorted((row for row in latest.values() if row.get("status") == "CLOSED"),
                             key=lambda row: row.get("closed_at") or "")
        for row in closed_rows:
            stamp = _parse_optional_iso(row.get("closed_at"))
            if stamp is None:
                raise ValueError("Closed position has no timestamp")
            restored_day.record_trade(_parse_float(row.get("total_pnl")) or 0.0, stamp,
                                      streak=streak_counts(row.get("position_id") or ""))
            if not row.get("exit_premium"):
                restored_day.valuation_incomplete = True
        state.day_state = restored_day
        active = [p for p in saved_positions.values() if p.is_open]
        if len(active) > 1:
            raise ValueError("Multiple active positions")
        if active:
            state.open_position = active[0]
            state.open_position_id = active[0].position_id
        elif open_position and open_position not in saved_positions:
            raise ValueError("Legacy open position lacks complete recovery metadata")
        else:
            state.open_position_id = None
            alert_state.signal_state = SignalState.FLAT
    except (ValueError, TypeError, KeyError, AttributeError):
        state.recovery_error = "Paper position recovery is incomplete or corrupt; new session blocked"
        notes.append(state.recovery_error)
    if state.open_position is None and exits:
        stamp = _parse_optional_iso(exits[-1].get("timestamp"))
        if stamp is not None:
            alert_state.last_exit_alert_at = stamp
            alert_state.cooldown_until = stamp + timedelta(minutes=max(settings.risk.cooldown_after_loss_minutes, 5))
            alert_state.signal_state = SignalState.COOLDOWN
    state.recovered = bool(snapshots or alerts or trades)
    state.notes = tuple(notes)

    if state.recovered:
        LOGGER.info("Recovered today's state: %s", "; ".join(notes) or "no activity")
    return state


def already_analysed(state: RecoveredState, candle_start: datetime) -> bool:
    """True when this candle was already processed before the restart.

    Prevents a duplicate alert for a bar that had already been journalled.
    """
    if state.last_candle_start is None:
        return False
    return candle_start <= state.last_candle_start
