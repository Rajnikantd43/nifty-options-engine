"""One analysis cycle, end to end.

This module is the **single** implementation of the strategy. Live analysis and
replay both call `AnalysisEngine.run_cycle()` with the same inputs, so a
backtest cannot silently diverge from what ran in the market. There is no second
copy of the signal, risk or exit logic anywhere in this project.

Pipeline order, matching the target architecture:

    closed candle -> technical -> structure -> volatility -> regime
                  -> option metrics -> levels -> MarketSnapshot
                  -> deterministic signal -> AI review -> risk
                  -> contract selection -> alert -> paper position
                  -> exit monitor on subsequent cycles

Look-ahead safety: `run_cycle` takes the candles that have already closed plus
the closing bar itself. It never reads a forming bar, and every derived value is
computed from that list alone.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Sequence
import threading
import time
from functools import wraps

from app.alerts.manager import AlertManager
from app.analysis import ai_analyzer, evidence as evidence_module, regime as regime_module
from app.analysis import signal_engine
from app.analysis.ai_analyzer import AIAnalyzer
from app.config.settings import Settings
from app.indicators import levels as levels_module
from app.indicators import structure as structure_module
from app.indicators import technical as technical_module
from app.market_data.models import (
    AIDecision, Candidate, Candle, CycleResult, Decision, Direction, ExitAction,
    ExitReason, HealthReport, MarketSnapshot, OptionChainSnapshot, PaperPosition,
    Regime, SignalState,
)
from app.options import contract_selector, option_metrics as metrics_module, premium_checks
from app.options.contracts import ContractRegistry
from app.positions import exit_engine, paper_position
from app.risk.risk_engine import RiskEngine, build_entry_plan
from app.storage.journal import Journal
from app.utils.logging import get_logger
from app.utils.time_utils import candle_close_time, require_aware

# Recoverable paper policy: how long the main loop waits (outside the position
# lock) for the OPEN transition's fsync before reporting the entry as opened.
ENTRY_COMMIT_SECONDS = 3.0

LOGGER = get_logger("engine")
_CURRENT_QUOTE = object()


def serialized_position(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.position_lock:
            # Diagnostics (24 Oct): who holds the lock, for risk-gap evidence.
            previous = getattr(self, "_lock_holder", None)
            self._lock_holder = (threading.current_thread().name, method.__name__, time.monotonic())
            try:
                return method(self, *args, **kwargs)
            finally:
                self._lock_holder = previous
    return call


@dataclass
class CycleInputs:
    """Everything one cycle needs, gathered by the caller (live or replay)."""

    closed_candles: Sequence[Candle]
    spot: float
    option_chain: OptionChainSnapshot | None
    health: HealthReport
    vix: float | None = None
    vix_change: float | None = None
    vix_change_percent: float | None = None
    vix_short_term_change: float | None = None
    # IV rank inputs, computed by the caller from daily India VIX history.
    vix_percentile: float | None = None
    vix_history_days: int = 0
    expiry: str | None = None
    now: datetime | None = None
    news_context: dict = field(default_factory=dict)
    gift_context: dict = field(default_factory=dict)


class AnalysisEngine:
    """Runs the strategy for one closed analysis candle."""

    def __init__(
        self,
        settings: Settings,
        risk_engine: RiskEngine,
        alerts: AlertManager,
        journal: Journal | None = None,
        analyzer: AIAnalyzer | None = None,
        registry: ContractRegistry | None = None,
    ) -> None:
        self.settings = settings
        self.risk = risk_engine
        self.alerts = alerts
        self.journal = journal
        self.analyzer = analyzer if analyzer is not None else ai_analyzer.DisabledAnalyzer()
        self.registry = registry
        self.position_lock = threading.RLock()
        self.entry_guard = None  # live operational guard; replay rules unchanged
        self.monitor_guard = None
        # Real-order mirror (app.live.executor), set by the runner only when
        # PAPER_MODE=false. It follows paper transitions and never changes them.
        self.live = None

        self.position: PaperPosition | None = None
        self.closed_positions: list[PaperPosition] = []
        self.previous_regime: Regime | None = None
        self.cycles = 0
        self.call_candidates = 0
        self.put_candidates = 0
        self.no_trades = 0
        self.blocked = 0
        self.last_snapshot: MarketSnapshot | None = None
        # P0 2026-10-22 (PR08): counts between-candle checks that actually ran the
        # stop/target rules. An early return (no position context) never counts.
        self.stop_evaluations = 0
        # The option chain seen on the previous cycle, for premium confirmation.
        self.previous_chain: OptionChainSnapshot | None = None

    # --------------------------------------------------------------- snapshot

    def build_snapshot(self, inputs: CycleInputs) -> MarketSnapshot:
        """Derive every analytical layer from the closed candles alone."""
        strategy = self.settings.strategy
        closed = [candle for candle in inputs.closed_candles if candle.closed]
        if inputs.now is not None:
            closed = [c for c in closed if candle_close_time(c.start, c.interval_minutes) <= inputs.now]
        closed.sort(key=lambda candle: candle.start)
        last = closed[-1] if closed else None

        # A cycle's timestamp is the instant its candle CLOSED, never mid-bar.
        if last is not None:
            candle_start = last.start
            timestamp = candle_close_time(last.start, last.interval_minutes)
        else:
            timestamp = require_aware(inputs.now) if inputs.now else None
            candle_start = timestamp
        if inputs.now is not None:
            timestamp = require_aware(inputs.now)
        assert timestamp is not None and candle_start is not None

        chain = inputs.option_chain
        if chain is not None and not 0 <= (timestamp - chain.fetched_at).total_seconds() <= self.settings.feed.option_chain_stale_seconds:
            chain = None

        technical = technical_module.compute(closed, strategy, timestamp.date())
        structure = structure_module.classify(closed, strategy, technical.atr)
        metrics = metrics_module.compute(chain, inputs.spot, self.settings)
        volatility = regime_module.classify_volatility(
            vix=inputs.vix, vix_change=inputs.vix_change,
            vix_change_percent=inputs.vix_change_percent,
            vix_short_term_change=inputs.vix_short_term_change,
            atr=technical.atr, spot=inputs.spot, atm_iv=metrics.atm_iv,
            config=strategy, vix_percentile=inputs.vix_percentile,
            vix_history_days=inputs.vix_history_days)
        regime, _ = regime_module.classify(technical, structure, volatility,
                                           closed, strategy)
        level_set = levels_module.build(inputs.spot, technical, structure, metrics,
                                       self.settings)
        from app.analysis.historical_context import summarize

        return MarketSnapshot(
            timestamp=timestamp, candle_start=candle_start, spot=inputs.spot,
            underlying_key=self.settings.instruments.underlying_key,
            expiry=inputs.expiry, regime=regime, structure=structure,
            technical=technical, levels=level_set, volatility=volatility,
            option_metrics=metrics, option_chain=chain,
            health=inputs.health, last_closed_candle=last,
            candles_5m=tuple(closed[-60:]),
            historical_context=summarize(closed, timestamp),
            news_context=inputs.news_context,
            gift_context=inputs.gift_context,
            signal_state=self.alerts.state.signal_state,
        )

    # ------------------------------------------------------------- main cycle

    def run_cycle(self, inputs: CycleInputs,
                  new_candles: Sequence[Candle] = (),
                  minute_candles: Sequence[Candle] = ()) -> CycleResult:
        """Evaluate one closed candle and return the full audit record."""
        self.cycles += 1
        snapshot = self.build_snapshot(inputs)
        self.last_snapshot = snapshot
        self.alerts.release_cooldown(snapshot.timestamp)
        self.risk.roll_day(snapshot.timestamp.date())

        if self.position is not None and self.position.is_open:
            result = self._monitor_position(snapshot)
        else:
            result = self._look_for_entry(snapshot)

        if self.journal is not None:
            from app.replay.recorded_inputs import encode
            self.journal.write_candles(inputs.closed_candles, self.settings.strategy.analysis_interval_minutes)
            recorded = encode(inputs, self.settings, self.risk.lot_size(), result.ai)
            saved = self.journal.store.append_one("decision_inputs.csv", (snapshot.timestamp.isoformat(), recorded))
            if not saved:
                # 24 Oct: only a failed write latches. `healthy = healthy and saved`
                # re-latched on every write while a fault was still recovering, so
                # one miss kept the journal unhealthy (860 events on 23 Oct).
                self.journal.healthy = False
            self.journal.cycle(result, new_candles=new_candles,
                               minute_candles=minute_candles)
        self.previous_regime = snapshot.regime
        if snapshot.option_chain is not None:
            self.previous_chain = snapshot.option_chain
        return result

    @serialized_position
    def monitor_price(self, moment: datetime, spot: float, premium: float | None) -> CycleResult | None:
        """Check price/time stops between candles; never generate an entry here."""
        position = self.position
        if position is None or not position.is_open or self.last_snapshot is None:
            return None
        snapshot = replace(self.last_snapshot, timestamp=moment, spot=spot)
        if self.journal is not None:
            saved = self.journal.store.append_one("position_updates.csv", (moment.isoformat(), spot, premium))
            if not saved:
                self.journal.healthy = False
        paper_position.update_excursion(position, spot, premium)
        moved = paper_position.update_trailing_stop(position, spot, snapshot.technical.atr, self.settings)
        if moved and self.journal is not None:
            self.journal.write_paper_trade(position)
        decision = exit_engine._hard_exits(position, snapshot, premium, self.settings, moment)
        if decision is None:
            decision = exit_engine._target_exits(position, snapshot, self.settings)
        self.stop_evaluations += 1
        if decision is None:
            return None
        signal = signal_engine.evaluate(
            timestamp=moment, spot=spot, technical=snapshot.technical,
            structure=snapshot.structure, levels=snapshot.levels,
            volatility=snapshot.volatility, option_metrics=snapshot.option_metrics,
            regime=snapshot.regime, health=snapshot.health, settings=self.settings)
        result = self._apply_exit(snapshot, signal, decision, premium)
        if self.journal is not None:
            self.journal.write_signal(result)
        return result

    # ------------------------------------------------------------ entry path

    def _look_for_entry(self, snapshot: MarketSnapshot) -> CycleResult:
        signal = signal_engine.evaluate(
            timestamp=snapshot.timestamp, spot=snapshot.spot,
            technical=snapshot.technical, structure=snapshot.structure,
            levels=snapshot.levels, volatility=snapshot.volatility,
            option_metrics=snapshot.option_metrics, regime=snapshot.regime,
            health=snapshot.health, settings=self.settings,
            signal_state=snapshot.signal_state,
        )

        if signal.candidate is Candidate.CALL_CANDIDATE:
            self.call_candidates += 1
        elif signal.candidate is Candidate.PUT_CANDIDATE:
            self.put_candidates += 1
        else:
            self.no_trades += 1

        # AI runs only when it could change the outcome. A health-blocked cycle (stale
        # data, market closed) cannot become a trade; on 16 Oct a post-resume 17:45
        # cycle still sent stale inputs for review because the regime label changed.
        regime_changed = (self.previous_regime is not None
                          and self.previous_regime is not snapshot.regime)
        ai = AIDecision()
        if snapshot.health.may_signal and ai_analyzer.should_call(signal, self.settings.ai, regime_changed):
            ai = self.analyzer.analyse(snapshot, signal)

        candidate, notes = ai_analyzer.apply(signal, ai, self.settings)

        if candidate is Candidate.NO_TRADE:
            self.alerts.mark_watch(signal.candidate)
            decision = (Decision.NO_TRADE if signal.candidate is Candidate.NO_TRADE
                        else Decision.SIGNAL_BLOCKED)
            if decision is Decision.SIGNAL_BLOCKED:
                self.blocked += 1
            # Record the contract and plan this setup would have used, so the
            # blocked-signal review can measure what the AI veto or the filter
            # cost. Selection is pure; nothing is alerted or opened.
            what_if = signal.candidate if signal.direction else signal.filtered_candidate
            contract = plan = None
            if what_if is not None:
                contract, _ = self._select_contract(snapshot, what_if)
                plan, _ = self._build_plan(snapshot, what_if)
            return CycleResult(snapshot=snapshot, decision=decision, signal=signal,
                               ai=ai, contract=contract, plan=plan, notes=tuple(notes))

        direction = Direction.CALL if candidate is Candidate.CALL_CANDIDATE else Direction.PUT

        contract, rejections = self._select_contract(snapshot, candidate)
        if contract is None:
            notes.append("no tradeable contract: "
                         + (rejections[0] if rejections else "none available"))

        plan, plan_reasons = self._build_plan(snapshot, candidate)
        if plan is None:
            notes.append("no entry plan: "
                         + (plan_reasons[0] if plan_reasons else "no invalidation"))

        # Checks on the option itself, judged against market history the risk
        # engine does not hold; it adopts them as blocking reasons.
        market_blocks = [reason for reason in (
            premium_checks.iv_rank_block(snapshot.volatility, self.settings),
            premium_checks.premium_confirmation(
                contract, direction, self.previous_chain, snapshot.option_chain,
                snapshot.technical.atr, self.settings) if contract is not None else None,
        ) if reason]

        self._entry_commit_seq = None
        result = self._commit_entry(snapshot, signal, ai, candidate, direction,
                                    contract, plan, market_blocks, notes)
        return self._confirm_entry_commit(result)

    def _confirm_entry_commit(self, result: CycleResult) -> CycleResult:
        """Transaction protocol (recoverable paper policy, 2026-10-22): an entry is
        reported OPENED, and its notice released, only after the OPEN transition is
        durable. The wait happens outside the position lock, so the risk worker
        monitors the position meanwhile. An unconfirmed commit is reported as such;
        its notice stays HELD until the write lands (or is withdrawn after a
        restart that finds no committed position), and entries stay closed
        (POSITION_PERSISTENCE_UNCONFIRMED)."""
        seq = getattr(self, "_entry_commit_seq", None)
        self._entry_commit_seq = None
        if seq is None or result.position is None or not hasattr(self.journal, "wait_resolved"):
            return result
        state = self.journal.wait_resolved(seq, ENTRY_COMMIT_SECONDS)
        position_id = result.position.position_id
        if state in ("DURABLE", "RECONCILED"):
            self.journal.write_event("INFO", "entry_txn", "COMMITTED", f"{position_id} seq={seq}")
            return result
        self.journal.write_event("ERROR", "entry_txn", "COMMIT_UNCONFIRMED", f"{position_id} seq={seq} {state}")
        LOGGER.error("Paper entry %s not confirmed durable (%s); notice held, entries closed", position_id, state)
        return replace(result, alert_sent=False,
                       notes=tuple(result.notes) + (f"ENTRY_COMMIT_UNCONFIRMED: {state}",))

    @serialized_position
    def _commit_entry(self, snapshot, signal, ai, candidate, direction,
                      contract, plan, market_blocks, notes):
        if self.entry_guard is not None:
            blockers = self.entry_guard(snapshot)
            if self.position is not None and self.position.is_open:
                blockers.append("POSITION_CHANGED_DURING_REVIEW")
            if blockers:
                self.blocked += 1
                return CycleResult(snapshot=snapshot, decision=Decision.SIGNAL_BLOCKED,
                    signal=signal, ai=ai, contract=contract, plan=plan, notes=tuple(blockers))
        # The risk engine is last and its verdict is final.
        risk = self.risk.evaluate(snapshot.timestamp, candidate, contract, plan,
                                  market_blocks)
        if not risk.approved:
            self.blocked += 1
            self.alerts.mark_watch(signal.candidate)
            notes.extend(risk.reasons)
            return CycleResult(
                snapshot=snapshot, decision=Decision.SIGNAL_BLOCKED, signal=signal,
                ai=ai, risk=risk, contract=contract, plan=plan,
                notes=tuple(notes))

        assert contract is not None and plan is not None
        held = getattr(self.alerts, "durable_intent", False)
        if held:
            # The HELD notice names the exact transition it describes, so a restart
            # can tell whether this entry committed (transaction protocol).
            self.alerts.prepare_entry({
                "position_id": paper_position.new_position_id(snapshot.timestamp, direction, contract.strike),
                "is_open": True, "remaining_quantity": risk.quantity})
        sent, reason = self.alerts.send_entry(
            snapshot=snapshot, signal=signal, contract=contract, plan=plan,
            ai=ai if ai.available else None, lots=risk.lots, quantity=risk.quantity)
        if not sent:
            notes.append(f"alert not sent: {reason}")
            return CycleResult(
                snapshot=snapshot, decision=Decision.NO_TRADE, signal=signal,
                ai=ai, risk=risk, contract=contract, plan=plan,
                notes=tuple(notes))

        # Even bounded alert persistence can cross the freshness boundary. Do
        # not turn an already announced proposal into a backdated paper fill.
        # Stabilization 2026-10-22 (paper "recoverable" policy only): the setup
        # notice is a HELD durable intent here, not yet sent. A refusal withdraws
        # it (nothing to cancel); an opened position releases it for delivery
        # once its OPEN transition is durable.
        blockers = self.entry_guard(snapshot) if self.entry_guard is not None else []
        if blockers:
            self.blocked += 1
            self.alerts.go_flat()
            if held:
                self.alerts.withdraw_entry()
            else:
                self.alerts.notify("OPS: paper entry cancelled", "; ".join(blockers))
            return CycleResult(snapshot=snapshot, decision=Decision.SIGNAL_BLOCKED,
                signal=signal, ai=ai, risk=risk, contract=contract, plan=plan,
                notes=tuple(blockers))
        position = self._open_paper_position(snapshot, signal, contract, plan, risk)
        if held:
            seq = self.journal.last_seq() if hasattr(self.journal, "last_seq") else None
            self._entry_commit_seq = seq
            self.alerts.release_entry(None if seq is None else (lambda s=seq: self.journal.is_resolved(s)))
        self._journal_alert(snapshot, "ENTRY", str(direction), contract, position)
        if self.live is not None:
            self.live.on_entry(position)

        decision = (Decision.BUY_CALL_ALERT if direction is Direction.CALL
                    else Decision.BUY_PUT_ALERT)
        return CycleResult(
            snapshot=snapshot, decision=decision, signal=signal, ai=ai, risk=risk,
            contract=contract, plan=plan, position=position, alert_sent=True,
            notes=tuple(notes))

    def _select_contract(self, snapshot: MarketSnapshot, candidate: Candidate):
        direction = Direction.CALL if candidate is Candidate.CALL_CANDIDATE else Direction.PUT
        return contract_selector.select(
            direction=direction, spot=snapshot.spot, chain=snapshot.option_chain,
            settings=self.settings, registry=self.registry)

    def _build_plan(self, snapshot: MarketSnapshot, candidate: Candidate):
        direction = Direction.CALL if candidate is Candidate.CALL_CANDIDATE else Direction.PUT
        return build_entry_plan(
            direction=direction, spot=snapshot.spot, technical=snapshot.technical,
            structure=snapshot.structure, levels=snapshot.levels,
            settings=self.settings)

    def _open_paper_position(self, snapshot, signal, contract, plan, risk) -> PaperPosition:
        from app.analysis.signal_engine import supporting_and_conflicting

        direction = plan.direction
        _, _, _, stop_premium = self.risk.size_position(contract, plan)
        supporting, _ = supporting_and_conflicting(signal)
        position = paper_position.open_position(
            position_id=paper_position.new_position_id(
                snapshot.timestamp, direction, contract.strike),
            direction=direction, opened_at=snapshot.timestamp,
            entry_spot=snapshot.spot, contract=contract, plan=plan,
            quantity=risk.quantity, lots=risk.lots, stop_premium=stop_premium,
            thesis=signal.reasons, evidence=supporting,
            confidence=signal.confidence, settings=self.settings,
        )
        self.position = position
        self.risk.state.alerts_sent += 1
        if self.journal is not None:
            self.journal.write_paper_trade(position)
        return position

    # ----------------------------------------------------------- monitor path

    def _current_premium(self, snapshot: MarketSnapshot) -> float | None:
        """Refresh the held contract from the newest chain, then take the bid."""
        position = self.position
        assert position is not None
        chain = snapshot.option_chain
        if chain is None or not 0 <= (snapshot.timestamp - chain.fetched_at).total_seconds() <= self.settings.feed.option_chain_stale_seconds:
            return None
        if not any(leg is not None and leg.instrument_key == position.contract.instrument_key
                   for strike in chain.strikes for leg in (strike.call, strike.put)):
            return None
        refreshed = contract_selector.refresh_price(position.contract,
                                                    snapshot.option_chain)
        paper_position.refresh_contract(position, refreshed)
        return paper_position.exit_fill_price(position.contract)

    @serialized_position
    def _monitor_position(self, snapshot: MarketSnapshot) -> CycleResult:
        """While a position is open the job is monitoring, not hunting entries."""
        blockers = self.monitor_guard(snapshot) if self.monitor_guard is not None else []
        if blockers:
            signal = signal_engine.evaluate(timestamp=snapshot.timestamp, spot=snapshot.spot,
                technical=snapshot.technical, structure=snapshot.structure, levels=snapshot.levels,
                volatility=snapshot.volatility, option_metrics=snapshot.option_metrics,
                regime=snapshot.regime, health=snapshot.health, settings=self.settings)
            return CycleResult(snapshot=snapshot, decision=Decision.HOLD, signal=signal,
                               ai=AIDecision(), position=self.position, notes=tuple(blockers))
        position = self.position
        if position is None or not position.is_open:
            # Independent hard-exit worker may have closed it while this cycle
            # was computing its snapshot. Never reopen or exit it twice.
            signal = signal_engine.evaluate(timestamp=snapshot.timestamp, spot=snapshot.spot,
                technical=snapshot.technical, structure=snapshot.structure, levels=snapshot.levels,
                volatility=snapshot.volatility, option_metrics=snapshot.option_metrics,
                regime=snapshot.regime, health=snapshot.health, settings=self.settings)
            return CycleResult(snapshot=snapshot, decision=Decision.NO_TRADE, signal=signal,
                               ai=AIDecision(), notes=("POSITION_ALREADY_CLOSED",))

        premium = self._current_premium(snapshot)
        paper_position.update_excursion(position, snapshot.spot, premium)
        paper_position.update_trailing_stop(position, snapshot.spot,
                                           snapshot.technical.atr, self.settings)

        signal = signal_engine.evaluate(
            timestamp=snapshot.timestamp, spot=snapshot.spot,
            technical=snapshot.technical, structure=snapshot.structure,
            levels=snapshot.levels, volatility=snapshot.volatility,
            option_metrics=snapshot.option_metrics, regime=snapshot.regime,
            health=snapshot.health, settings=self.settings,
            signal_state=snapshot.signal_state,
        )

        decision = exit_engine.evaluate(position, snapshot, premium, self.settings)

        return self._apply_exit(snapshot, signal, decision, premium)

    def _apply_exit(self, snapshot, signal, decision, premium) -> CycleResult:
        """One exit lifecycle shared by candle and between-candle monitoring."""
        position = self.position
        assert position is not None

        if decision.action is ExitAction.HOLD:
            if self.journal is not None:
                self.journal.write_paper_trade(position)
            return CycleResult(snapshot=snapshot, decision=Decision.HOLD,
                               signal=signal, ai=AIDecision(),
                               exit_decision=decision, position=position,
                               notes=decision.evidence)

        if decision.action is ExitAction.PARTIAL_EXIT and premium is not None:
            lot_size = position.quantity // max(position.lots, 1)
            if position.remaining_quantity <= lot_size:
                return self._close(snapshot, signal, decision, premium)
            paper_position.apply_partial_exit(position, premium, decision.fraction,
                                              snapshot.timestamp, self.settings)
            if self.journal is not None:
                self.journal.write_paper_trade(position)
                self._gate_notice_on_commit(position)
            if self.live is not None:
                self.live.on_exit(position, decision.fraction)
            delivered = self.alerts.send_exit(position, snapshot,
                                  decision.reason or ExitReason.TARGET,
                                  decision.evidence, premium, partial=True)
            self._journal_alert(snapshot, "PARTIAL_EXIT", str(position.direction),
                                position.contract, position, premium)
            return CycleResult(snapshot=snapshot, decision=Decision.EXIT_ALERT,
                               signal=signal, ai=AIDecision(),
                               exit_decision=decision, position=position,
                               alert_sent=delivered, notes=decision.evidence)

        return self._close(snapshot, signal, decision, premium)

    def _close(self, snapshot, signal, decision, premium) -> CycleResult:
        position = self.position
        assert position is not None and decision.reason is not None

        paper_position.close_position(position, premium, snapshot.spot,
                                      decision.reason, snapshot.timestamp,
                                      self.settings)
        # Transition record precedes external notification. Bounded live storage
        # reports an unacknowledged write as unhealthy and preserves its queue.
        if self.journal is not None:
            self.journal.write_paper_trade(position)
            self._gate_notice_on_commit(position)
        if self.live is not None:
            self.live.on_exit(position)
        # P0 2026-10-22 (PR04): the financial transition completes even when the
        # notification raises. The exception still propagates (the live risk
        # worker latches entries closed); a retry finds the position flat.
        try:
            delivered = self.alerts.send_exit(position, snapshot, decision.reason,
                                             decision.evidence, premium)
        finally:
            self.risk.state.record_trade(position.total_pnl, snapshot.timestamp,
                                         streak=not self._live_unfilled(position.position_id))
            if premium is None:
                self.risk.state.valuation_incomplete = True
            self.closed_positions.append(position)
            self.position = None
        self._journal_alert(snapshot, "EXIT", str(position.direction),
                            position.contract, position, premium)
        return CycleResult(snapshot=snapshot, decision=Decision.EXIT_ALERT,
                           signal=signal, ai=AIDecision(),
                           exit_decision=decision, position=position,
                           alert_sent=delivered, notes=decision.evidence)

    def _live_unfilled(self, position_id: str) -> bool:
        """rc-.47: True only when the live record shows this paper entry never filled
        for real. Any doubt (no live mirror, an error) keeps the streak counting."""
        check = getattr(self.live, "live_unfilled", None)
        if check is None:
            return False
        try:
            return bool(check(position_id))
        except Exception:       # never let the streak bookkeeping break an exit
            return False

    def _gate_notice_on_commit(self, position) -> None:
        """Recoverable policy: the exit notice that follows is HELD until the
        transition just written is durable (an exit is never announced before it is
        recorded). Monitoring and accounting do not wait for it."""
        if not getattr(self.alerts, "durable_intent", False) or not hasattr(self.journal, "last_seq"):
            return
        seq = self.journal.last_seq()
        if seq is None:
            return
        self.alerts.expect_commit({"position_id": position.position_id, "is_open": position.is_open,
                                   "remaining_quantity": position.remaining_quantity},
                                  lambda s=seq: self.journal.is_resolved(s))

    # ------------------------------------------------------------ end of day

    @serialized_position
    def force_close(self, snapshot: MarketSnapshot, *, premium_override=_CURRENT_QUOTE) -> CycleResult | None:
        """Mandatory end-of-day close. Nothing may override this."""
        if self.position is None or not self.position.is_open:
            return None
        premium = (self._current_premium(snapshot) if premium_override is _CURRENT_QUOTE
                   else premium_override)
        decision = exit_engine.mandatory_close(self.position, snapshot, premium,
                                                self.settings)
        signal = signal_engine.evaluate(
            timestamp=snapshot.timestamp, spot=snapshot.spot,
            technical=snapshot.technical, structure=snapshot.structure,
            levels=snapshot.levels, volatility=snapshot.volatility,
            option_metrics=snapshot.option_metrics, regime=snapshot.regime,
            health=snapshot.health, settings=self.settings)
        result = self._close(snapshot, signal, decision, premium)
        if self.journal is not None:
            self.journal.write_signal(result)
        return result

    # ------------------------------------------------------------- journalling

    def _journal_alert(self, snapshot: MarketSnapshot, kind: str, direction: str,
                       contract, position: PaperPosition | None,
                       premium: float | None = None) -> None:
        if self.journal is None:
            return
        self.journal.write_alert(
            timestamp=snapshot.timestamp, kind=kind, direction=direction,
            instrument_key=contract.instrument_key if contract else None,
            strike=contract.strike if contract else None,
            option_type=str(contract.option_type) if contract else None,
            premium=premium if premium is not None
            else (position.entry_premium if position else None),
            spot=snapshot.spot, deliveries=self.alerts.last_deliveries,
            subject=f"{kind} {direction}")

    # ------------------------------------------------------------- restoration

    def restore_position(self, position: PaperPosition) -> None:
        """Re-adopt an open position after a restart."""
        self.position = position
        self.alerts.state.signal_state = (
            SignalState.CALL_ACTIVE if position.direction is Direction.CALL
            else SignalState.PUT_ACTIVE)
        LOGGER.info("Re-adopted open paper position %s", position.position_id)

    def stats(self) -> dict[str, int]:
        return {
            "cycles": self.cycles,
            "call_candidates": self.call_candidates,
            "put_candidates": self.put_candidates,
            "no_trades": self.no_trades,
            "blocked": self.blocked,
            "closed_positions": len(self.closed_positions),
        }
