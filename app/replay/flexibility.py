"""Offline, independent-observation sensitivity test, NOT a P&L backtest.

Preserves saved capital/risk limits. No journal writes, network or remote alerts.
New candidates lack a valid historical AI review and are blocked explicitly.
"""
from dataclasses import replace
from io import StringIO

from app.alerts.console import ConsoleNotifier
from app.alerts.manager import AlertManager
from app.engine.analysis_engine import AnalysisEngine
from app.market_data.models import AIDecision
from app.replay.replay_engine import _RecordedAIConfig
from app.risk.risk_engine import RiskEngine, DayState


def evaluate(inputs, settings, lot, ai, ai_enabled, *, rr=None, breakout_room=None,
             original_candidate=None):
    saved = replace(settings,
        risk=replace(settings.risk, min_reward_risk=rr if rr is not None else settings.risk.min_reward_risk),
        strategy=replace(settings.strategy, breakout_min_room_atr=breakout_room if breakout_room is not None else settings.strategy.breakout_min_room_atr),
        ai=_RecordedAIConfig(enabled=ai_enabled, required=settings.ai.required),
        alerts=replace(settings.alerts, require_remote=False))
    alerts = AlertManager(saved, [ConsoleNotifier(StringIO())])
    risk = RiskEngine(saved, DayState(day=inputs.now.date()))
    risk.lot_size_override = lot
    class Review:
        def available(self):
            return ai.available
        def analyse(self, snapshot, signal):
            if original_candidate is not None and signal.candidate != original_candidate:
                return AIDecision(available=True, raw_valid=False,
                                  error="New experimental candidate has no historical AI review")
            return ai
    engine = AnalysisEngine(saved, risk, alerts, analyzer=Review())
    result = engine.run_cycle(inputs)
    one_lot = None
    if result.contract is not None and result.plan is not None:
        premium = result.contract.ask_price or result.contract.last_price
        _, _, _, stop = risk.size_position(result.contract, result.plan)
        one_lot = {"lot_size": lot, "premium_cash": round(premium * lot, 2),
                   "approx_planned_loss": round((premium - stop) * lot, 2),
                   "risk_budget": saved.risk.max_loss_per_trade,
                   "paper_capital": saved.risk.paper_capital}
    return {"timestamp": inputs.now.isoformat(), "candidate": str(result.signal.candidate),
            "decision": str(result.decision), "notes": list(result.notes),
            "signal_blocks": list(result.signal.blocking_reasons), "one_lot": one_lot,
            "new_candidate_without_ai_review": original_candidate is not None and result.signal.candidate != original_candidate,
            "breakout_structure": str(result.snapshot.structure.structure)}
