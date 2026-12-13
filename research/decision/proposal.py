"""Typed research-side DecisionProposal (weekend sprint contract, version 1).

A proposal states what the system would do at one as-of time and why, including
abstention. It is advisory and offline: it is never read by the trading runner.
`validate()` enforces internal consistency; an invalid proposal is an error, not
something to repair silently.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import StrEnum

SCHEMA_VERSION = 1


class Signal(StrEnum):
    BUY_CE = "BUY_CE"
    BUY_PE = "BUY_PE"
    WAIT = "WAIT"
    NO_TRADE = "NO_TRADE"


class EvidenceStatus(StrEnum):
    NO_EVIDENCE = "NO_EVIDENCE"                  # never tested
    REJECTED_HISTORICAL = "REJECTED_HISTORICAL"  # tested and failed after costs
    EXPLORATORY = "EXPLORATORY"                  # tested only on exposed data
    FORWARD_CANDIDATE = "FORWARD_CANDIDATE"      # frozen, under prospective observation


# Machine-readable abstention / waiting reasons. New codes are added here, never free text.
REASONS = {
    "NO_SNAPSHOT", "LOOKAHEAD_REJECTED", "HEALTH_BLOCKED", "NO_CANDIDATE", "ENGINE_FILTERED",
    "NO_CONTRACT", "QUOTE_NO_QUOTE", "QUOTE_FUTURE_QUOTE", "QUOTE_STALE", "QUOTE_INVALID",
    "QUOTE_WIDE_SPREAD", "GREEKS_MISSING", "TARGET_BELOW_COST_HURDLE", "PLAN_INCONSISTENT",
    "STRATEGY_REJECTED_HISTORICAL", "OUTSIDE_ENTRY_WINDOW", "UNKNOWN_REGIME", "POSITION_OPEN",
}


@dataclass(frozen=True)
class Levels:
    """Entry, stop and target on one price scale (index points or option premium)."""
    entry: float
    stop: float
    target: float


@dataclass(frozen=True)
class DecisionProposal:
    run_id: str
    cycle_id: str
    forecast_id: str | None
    snapshot_id: str
    as_of: str
    regime: str
    regime_confidence: str | None
    strategy_id: str
    strategy_version: str
    evidence_status: EvidenceStatus
    signal: Signal
    reasons: tuple[str, ...] = ()
    instrument_key: str | None = None
    trading_symbol: str | None = None
    expiry: str | None = None
    strike: float | None = None
    option_type: str | None = None
    lot_size: int | None = None
    quote_time: str | None = None
    bid: float | None = None
    ask: float | None = None
    spread: float | None = None
    underlying: Levels | None = None
    option: Levels | None = None
    reward_risk_after_costs: float | None = None
    cost_hurdle_points: float | None = None
    horizons_minutes: tuple[int, ...] = ()
    forecast_uncertainty: str = "UNCALIBRATED"
    invalidation: tuple[str, ...] = ()
    feature_refs: tuple[str, ...] = ()
    supporting: tuple[str, ...] = ()
    conflicting: tuple[str, ...] = ()
    explanation: str = ""
    evidence_quality: str = "UNVERIFIED"
    model_validation: str = "UNVALIDATED"
    schema_version: int = SCHEMA_VERSION
    extra: dict = field(default_factory=dict)

    # ------------------------------------------------------------ checks
    def validate(self) -> "DecisionProposal":
        problems = []
        unknown = [r for r in self.reasons if r not in REASONS]
        if unknown:
            problems.append(f"unknown reason codes {unknown}")
        if self.signal in (Signal.NO_TRADE, Signal.WAIT):
            if not self.reasons:
                problems.append(f"{self.signal} requires at least one reason code")
        else:
            for name in ("instrument_key", "expiry", "strike", "option_type", "lot_size",
                         "quote_time", "bid", "ask", "underlying", "option", "cost_hurdle_points"):
                if getattr(self, name) is None:
                    problems.append(f"{self.signal} requires {name}")
            want = "CE" if self.signal is Signal.BUY_CE else "PE"
            if self.option_type is not None and self.option_type != want:
                problems.append(f"{self.signal} with option_type {self.option_type}")
            if self.bid is not None and self.ask is not None and not 0 < self.bid <= self.ask:
                problems.append("bid/ask not executable")
            if self.option is not None:
                o = self.option
                if not 0 < o.stop < o.entry < o.target:
                    problems.append("option levels must satisfy 0 < stop < entry < target (long premium)")
                if self.ask is not None and abs(o.entry - self.ask) > 1e-9:
                    problems.append("option entry must be the ask (a buy pays the ask)")
            if self.underlying is not None:
                u = self.underlying
                ok = (u.stop < u.entry < u.target) if self.signal is Signal.BUY_CE else (u.target < u.entry < u.stop)
                if not ok:
                    problems.append("underlying stop/entry/target inconsistent with direction")
            if not self.invalidation:
                problems.append("a trade proposal must state invalidation conditions")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    # ------------------------------------------------------------ identity
    def to_dict(self) -> dict:
        data = asdict(self)
        data["signal"] = self.signal.value
        data["evidence_status"] = self.evidence_status.value
        return data

    def proposal_id(self) -> str:
        canonical = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def to_json(self) -> str:
        return json.dumps({"proposal_id": self.proposal_id(), **self.to_dict()},
                          sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)
