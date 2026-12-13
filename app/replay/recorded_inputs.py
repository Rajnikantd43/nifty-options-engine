"""Lossless cycle inputs in a CSV JSON cell; candles reference the candle journal.

Only market data and strategy/risk settings are persisted. Credentials and
notification destinations are deliberately excluded.
"""

from dataclasses import asdict, replace
from datetime import time
import json
import math

from app.config.settings import FeedConfig, InstrumentConfig, RiskConfig, StrategyConfig
from app.engine.analysis_engine import CycleInputs
from app.market_data.models import (
    AIDecision, AIDecisionKind, Confidence, FeedState, HealthReport,
    OptionChainSnapshot, OptionLeg, OptionStrike, OptionType, SystemHealth,
)
from app.utils.time_utils import parse_iso


def encode(inputs, settings, lot_size, ai) -> str:
    data = asdict(inputs)
    data["closed_candles"] = [c.start.isoformat() for c in inputs.closed_candles if c.closed]
    document = {"version": 1, "inputs": data, "lot_size": lot_size,
                "strategy": asdict(settings.strategy), "risk": asdict(settings.risk),
                "instruments": asdict(settings.instruments), "feed": asdict(settings.feed),
                "ai": asdict(ai), "ai_enabled": settings.ai.is_active(),
                "ai_required": settings.ai.required}
    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [clean(v) for v in value]
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value
    return json.dumps(clean(document), allow_nan=False, separators=(",", ":"))


def decode(text, settings, candles):
    document = json.loads(text)
    if document["version"] != 1:
        raise ValueError("Unknown replay input schema")
    values = document["inputs"]
    lookup = {c.start.isoformat(): c for c in candles}
    values["closed_candles"] = [lookup[key] for key in values["closed_candles"]]
    values["now"] = parse_iso(values["now"]) if values["now"] else None
    chain = values["option_chain"]
    if chain is not None:
        chain["fetched_at"] = parse_iso(chain["fetched_at"])
        for strike in chain["strikes"]:
            for side in ("call", "put"):
                leg = strike[side]
                if leg is not None:
                    leg["option_type"] = OptionType(leg["option_type"])
                    strike[side] = OptionLeg(**leg)
        chain["strikes"] = tuple(OptionStrike(**s) for s in chain["strikes"])
        values["option_chain"] = OptionChainSnapshot(**chain)
    health = values["health"]
    health["status"] = SystemHealth(health["status"])
    health["feed_state"] = FeedState(health["feed_state"])
    health["last_closed_candle"] = parse_iso(health["last_closed_candle"]) if health["last_closed_candle"] else None
    health["blocking_reasons"] = tuple(health["blocking_reasons"])
    for field in ("underlying_age_seconds", "option_chain_age_seconds", "vix_age_seconds"):
        if health[field] is None:
            health[field] = float("inf")
    values["health"] = HealthReport(**health)
    risk = document["risk"]
    for key in risk:
        if key.endswith("_time"):
            risk[key] = time.fromisoformat(risk[key])
    saved = replace(settings, strategy=StrategyConfig(**document["strategy"]),
                    risk=RiskConfig(**risk), instruments=InstrumentConfig(**document["instruments"]),
                    feed=FeedConfig(**document["feed"]),
                    ai=replace(settings.ai, required=document.get("ai_required", False)),
                    alerts=replace(settings.alerts, require_remote=False))
    ai = document["ai"]
    ai["decision"] = AIDecisionKind(ai["decision"])
    ai["confidence"] = Confidence(ai["confidence"])
    for key in ("supporting_reasons", "conflicting_reasons", "risk_flags", "invalidation_conditions"):
        ai[key] = tuple(ai[key])
    return CycleInputs(**values), saved, document["lot_size"], AIDecision(**ai), document["ai_enabled"]
