"""Shared domain types.

Design rules enforced here:

* Every timestamp is timezone-aware IST.
* Optional market values are `None`, never `0.0`. A missing IV and an IV of
  zero mean different things, and fabricating zeros would let the strategy
  trade on data the broker never sent.
* `Candle.closed` is explicit. A forming candle can never be mistaken for a
  final one, which is the core defence against look-ahead bias.
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Any


# ------------------------------------------------------------------ enumerations

class StrEnum(str, Enum):
    """String-valued enum so CSV rows stay human-readable."""

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


class FeedState(StrEnum):
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"
    RECONNECTING = "RECONNECTING"
    STALE = "STALE"


class SystemHealth(StrEnum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNHEALTHY = "UNHEALTHY"


class SessionState(StrEnum):
    STARTING = "STARTING"
    WAITING_FOR_MARKET = "WAITING_FOR_MARKET"
    MARKET_OPEN = "MARKET_OPEN"
    MARKET_CLOSED = "MARKET_CLOSED"
    SHUTTING_DOWN = "SHUTTING_DOWN"


class MarketStructure(StrEnum):
    HH_HL = "HH_HL"
    LH_LL = "LH_LL"
    RANGE = "RANGE"
    BREAKOUT_UP = "BREAKOUT_UP"
    BREAKOUT_DOWN = "BREAKOUT_DOWN"
    UNCLEAR = "UNCLEAR"


class Regime(StrEnum):
    TRENDING_UP = "TRENDING_UP"
    TRENDING_DOWN = "TRENDING_DOWN"
    RANGE = "RANGE"
    HIGH_VOLATILITY = "HIGH_VOLATILITY"
    LOW_VOLATILITY = "LOW_VOLATILITY"
    UNCERTAIN = "UNCERTAIN"


class VolatilityBand(StrEnum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    EXTREME = "EXTREME"
    UNKNOWN = "UNKNOWN"


class Candidate(StrEnum):
    CALL_CANDIDATE = "CALL_CANDIDATE"
    PUT_CANDIDATE = "PUT_CANDIDATE"
    NO_TRADE = "NO_TRADE"


class Decision(StrEnum):
    """Final, user-facing outcome of one analysis cycle."""

    BUY_CALL_ALERT = "BUY_CALL_ALERT"
    BUY_PUT_ALERT = "BUY_PUT_ALERT"
    NO_TRADE = "NO_TRADE"
    HOLD = "HOLD"
    EXIT_ALERT = "EXIT_ALERT"
    SIGNAL_BLOCKED = "SIGNAL_BLOCKED"


class AIDecisionKind(StrEnum):
    CALL_SETUP = "CALL_SETUP"
    PUT_SETUP = "PUT_SETUP"
    NO_TRADE = "NO_TRADE"


class Confidence(StrEnum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"


class SignalState(StrEnum):
    FLAT = "FLAT"
    CALL_WATCH = "CALL_WATCH"
    PUT_WATCH = "PUT_WATCH"
    CALL_ACTIVE = "CALL_ACTIVE"
    PUT_ACTIVE = "PUT_ACTIVE"
    COOLDOWN = "COOLDOWN"


class Direction(StrEnum):
    CALL = "CALL"
    PUT = "PUT"


class OptionType(StrEnum):
    CE = "CE"
    PE = "PE"


class ExitReason(StrEnum):
    STOP_LOSS = "STOP_LOSS"
    TARGET = "TARGET"
    TRAILING_STOP = "TRAILING_STOP"
    STRUCTURE_INVALIDATED = "STRUCTURE_INVALIDATED"
    VWAP_INVALIDATION = "VWAP_INVALIDATION"
    MOMENTUM_REVERSAL = "MOMENTUM_REVERSAL"
    OPTION_CHAIN_REVERSAL = "OPTION_CHAIN_REVERSAL"
    VOLATILITY_EVENT = "VOLATILITY_EVENT"
    TIME_EXIT = "TIME_EXIT"
    END_OF_DAY_EXIT = "END_OF_DAY_EXIT"


class ExitAction(StrEnum):
    HOLD = "HOLD"
    EXIT = "EXIT"
    PARTIAL_EXIT = "PARTIAL_EXIT"


class OIInterpretation(StrEnum):
    LONG_BUILDUP = "LONG_BUILDUP"
    SHORT_BUILDUP = "SHORT_BUILDUP"
    SHORT_COVERING = "SHORT_COVERING"
    LONG_UNWINDING = "LONG_UNWINDING"
    INCONCLUSIVE = "INCONCLUSIVE"


# ----------------------------------------------------------------- market data

@dataclass(frozen=True)
class Tick:
    """One normalised update for one instrument."""

    instrument_key: str
    timestamp: datetime
    last_price: float
    close_price: float | None = None
    last_quantity: int | None = None
    volume_today: int | None = None
    open_interest: float | None = None
    implied_volatility: float | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    bid_qty: int | None = None
    ask_qty: int | None = None
    average_price: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    # Observability (research copy, 18 Nov): the LOCAL time this frame was received, separate from
    # `timestamp` (the exchange's last-trade time). None when unknown (never invented). Not used
    # by any trading decision or freshness check.
    received_at: datetime | None = None
    # The exchange last-trade time exactly as sent; None when the frame had no valid ltt (then
    # `timestamp` holds the receive-time fallback used by trading). Observability only.
    exchange_ltt: datetime | None = None

    @property
    def change(self) -> float | None:
        if self.close_price is None:
            return None
        return self.last_price - self.close_price

    @property
    def change_percent(self) -> float | None:
        if self.close_price in (None, 0):
            return None
        assert self.close_price is not None
        return (self.last_price - self.close_price) / self.close_price * 100.0


@dataclass
class Candle:
    """An OHLCV bar. `closed` is authoritative; never infer it from the clock."""

    instrument_key: str
    start: datetime
    interval_minutes: int
    open: float
    high: float
    low: float
    close: float
    volume: int = 0
    turnover: float = 0.0
    tick_count: int = 0
    closed: bool = False

    @property
    def typical_price(self) -> float:
        return (self.high + self.low + self.close) / 3.0

    @property
    def range(self) -> float:
        return self.high - self.low

    @property
    def is_bullish(self) -> bool:
        return self.close > self.open

    def copy(self) -> "Candle":
        return Candle(**asdict(self))


@dataclass(frozen=True)
class OptionLeg:
    """One side (CE or PE) of one strike, exactly as reported. No fabrication."""

    instrument_key: str
    option_type: OptionType
    last_price: float | None = None
    close_price: float | None = None
    open_interest: float | None = None
    previous_open_interest: float | None = None
    volume: int | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    bid_qty: int | None = None
    ask_qty: int | None = None
    implied_volatility: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    probability_of_profit: float | None = None

    @property
    def oi_change(self) -> float | None:
        if self.open_interest is None or self.previous_open_interest is None:
            return None
        return self.open_interest - self.previous_open_interest

    @property
    def oi_change_percent(self) -> float | None:
        change = self.oi_change
        if change is None or not self.previous_open_interest:
            return None
        return change / self.previous_open_interest * 100.0

    @property
    def price_change(self) -> float | None:
        if self.last_price is None or self.close_price is None:
            return None
        return self.last_price - self.close_price

    @property
    def spread(self) -> float | None:
        if self.bid_price is None or self.ask_price is None:
            return None
        if self.bid_price <= 0 or self.ask_price <= 0 or self.ask_price < self.bid_price:
            return None
        return self.ask_price - self.bid_price

    @property
    def mid_price(self) -> float | None:
        if self.bid_price is None or self.ask_price is None:
            return None
        if self.bid_price <= 0 or self.ask_price <= 0:
            return None
        return (self.bid_price + self.ask_price) / 2.0

    @property
    def spread_percent(self) -> float | None:
        """Spread as a percentage of mid. The liquidity gate uses this."""
        spread, mid = self.spread, self.mid_price
        if spread is None or not mid:
            return None
        return spread / mid * 100.0

    def is_tradeable(self, min_oi: int, min_volume: int, max_spread_percent: float) -> tuple[bool, list[str]]:
        """Liquidity gate. Returns the reasons for rejection, not just a verdict."""
        problems: list[str] = []
        if self.last_price is None or self.last_price <= 0:
            problems.append("no last traded price")
        if self.open_interest is None:
            problems.append("open interest unavailable")
        elif self.open_interest < min_oi:
            problems.append(f"OI {self.open_interest:,.0f} below minimum {min_oi:,}")
        if self.volume is None:
            problems.append("volume unavailable")
        elif self.volume < min_volume:
            problems.append(f"volume {self.volume:,} below minimum {min_volume:,}")
        spread_percent = self.spread_percent
        if spread_percent is None:
            problems.append("bid/ask unavailable")
        elif spread_percent > max_spread_percent:
            problems.append(f"spread {spread_percent:.2f}% above maximum {max_spread_percent:.2f}%")
        return (not problems), problems


@dataclass(frozen=True)
class OptionStrike:
    """CE and PE for one strike of one expiry."""

    strike: float
    expiry: str
    call: OptionLeg | None = None
    put: OptionLeg | None = None
    broker_pcr: float | None = None

    def leg(self, option_type: OptionType) -> OptionLeg | None:
        return self.call if option_type is OptionType.CE else self.put


@dataclass(frozen=True)
class OptionChainSnapshot:
    """One option-chain read for one expiry, at one instant."""

    underlying_key: str
    expiry: str
    fetched_at: datetime
    spot: float | None
    strikes: tuple[OptionStrike, ...] = ()

    def strike_at(self, strike: float) -> OptionStrike | None:
        for item in self.strikes:
            if abs(item.strike - strike) < 1e-6:
                return item
        return None

    @property
    def strike_prices(self) -> tuple[float, ...]:
        return tuple(item.strike for item in self.strikes)


@dataclass(frozen=True)
class OptionMetrics:
    """Derived option-chain analytics. Every field may legitimately be None."""

    atm_strike: float | None = None
    total_call_oi: float | None = None
    total_put_oi: float | None = None
    pcr_oi: float | None = None
    total_call_oi_change: float | None = None
    total_put_oi_change: float | None = None
    pcr_oi_change: float | None = None
    max_call_oi_strike: float | None = None
    max_put_oi_strike: float | None = None
    max_call_oi_addition_strike: float | None = None
    max_put_oi_addition_strike: float | None = None
    call_unwinding_strikes: tuple[float, ...] = ()
    put_unwinding_strikes: tuple[float, ...] = ()
    call_resistance: float | None = None
    put_support: float | None = None
    atm_straddle: float | None = None
    atm_call_iv: float | None = None
    atm_put_iv: float | None = None
    atm_iv: float | None = None
    call_oi_interpretation: OIInterpretation = OIInterpretation.INCONCLUSIVE
    put_oi_interpretation: OIInterpretation = OIInterpretation.INCONCLUSIVE
    bias: str = "NEUTRAL"
    bias_reasons: tuple[str, ...] = ()
    strikes_seen: int = 0
    strikes_with_greeks: int = 0


@dataclass(frozen=True)
class TechnicalSnapshot:
    """Indicator values computed from CLOSED candles only."""

    ema_fast: float | None = None
    ema_mid: float | None = None
    ema_slow: float | None = None
    vwap: float | None = None
    rsi: float | None = None
    macd: float | None = None
    macd_signal: float | None = None
    macd_histogram: float | None = None
    atr: float | None = None
    # False for indices, which publish no traded volume, so `vwap` is then the
    # mean typical price rather than a volume-weighted average. See
    # indicators/technical.py for why this distinction is surfaced.
    vwap_volume_weighted: bool = False
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    previous_day_high: float | None = None
    previous_day_low: float | None = None
    previous_day_close: float | None = None
    opening_range_high: float | None = None
    opening_range_low: float | None = None
    distance_from_vwap: float | None = None
    distance_from_vwap_atr: float | None = None
    relative_volume: float | None = None
    candles_used: int = 0
    ready: bool = False
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Swing:
    timestamp: datetime
    price: float
    is_high: bool


@dataclass(frozen=True)
class StructureSnapshot:
    structure: MarketStructure = MarketStructure.UNCLEAR
    swing_highs: tuple[Swing, ...] = ()
    swing_lows: tuple[Swing, ...] = ()
    last_swing_high: float | None = None
    last_swing_low: float | None = None
    consolidating: bool = False
    failed_breakout: bool = False
    failed_breakout_up: bool = False      # traded above the swing high, closed back below it
    failed_breakout_down: bool = False    # traded below the swing low, closed back above it
    retest: bool = False
    range_high: float | None = None
    range_low: float | None = None
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class Level:
    """A support or resistance level with its provenance."""

    price: float
    kind: str
    source: str
    weight: float
    evidence: str

    @property
    def is_support(self) -> bool:
        return self.kind == "SUPPORT"


@dataclass(frozen=True)
class LevelSet:
    levels: tuple[Level, ...] = ()

    def supports_below(self, price: float) -> tuple[Level, ...]:
        found = [item for item in self.levels if item.price < price]
        return tuple(sorted(found, key=lambda item: price - item.price))

    def resistances_above(self, price: float) -> tuple[Level, ...]:
        found = [item for item in self.levels if item.price > price]
        return tuple(sorted(found, key=lambda item: item.price - price))

    def nearest_support(self, price: float) -> Level | None:
        found = self.supports_below(price)
        return found[0] if found else None

    def nearest_resistance(self, price: float) -> Level | None:
        found = self.resistances_above(price)
        return found[0] if found else None


@dataclass(frozen=True)
class VolatilitySnapshot:
    vix: float | None = None
    vix_change: float | None = None
    vix_change_percent: float | None = None
    vix_short_term_change: float | None = None
    atr: float | None = None
    atr_percent: float | None = None
    atm_iv: float | None = None
    band: VolatilityBand = VolatilityBand.UNKNOWN
    reasons: tuple[str, ...] = ()
    # Share (0-100) of the last year's daily India VIX closes below the current
    # VIX: an IV rank for NIFTY options. None without enough history.
    vix_percentile: float | None = None
    vix_history_days: int = 0


@dataclass(frozen=True)
class EvidenceItem:
    """One named, individually stored piece of evidence."""

    name: str
    category: str
    side: str
    weight: float
    detail: str

    def as_text(self) -> str:
        return f"{self.name}: {self.detail}"


@dataclass(frozen=True)
class EvidenceResult:
    bullish_score: float = 0.0
    bearish_score: float = 0.0
    items: tuple[EvidenceItem, ...] = ()

    @property
    def bullish_items(self) -> tuple[EvidenceItem, ...]:
        return tuple(item for item in self.items if item.side == "BULLISH")

    @property
    def bearish_items(self) -> tuple[EvidenceItem, ...]:
        return tuple(item for item in self.items if item.side == "BEARISH")

    @property
    def neutral_items(self) -> tuple[EvidenceItem, ...]:
        return tuple(item for item in self.items if item.side == "NEUTRAL")

    def for_side(self, side: str) -> tuple[EvidenceItem, ...]:
        return tuple(item for item in self.items if item.side == side)


@dataclass(frozen=True)
class HealthReport:
    status: SystemHealth = SystemHealth.UNHEALTHY
    feed_state: FeedState = FeedState.DISCONNECTED
    underlying_age_seconds: float = float("inf")
    option_chain_age_seconds: float = float("inf")
    vix_age_seconds: float = float("inf")
    last_closed_candle: datetime | None = None
    indicators_ready: bool = False
    ai_available: bool = False
    alerts_healthy: bool = True
    disk_writable: bool = True
    blocking_reasons: tuple[str, ...] = ()

    @property
    def may_signal(self) -> bool:
        """Hard gate. New signals require no blocking reason at all."""
        return not self.blocking_reasons


@dataclass(frozen=True)
class MarketSnapshot:
    """Everything one decision was based on. The audit unit of this system.

    Reproducibility requirement: given this object and the engine code, the
    same decision must follow. Nothing in a decision may come from outside it.
    """

    timestamp: datetime
    candle_start: datetime
    spot: float
    underlying_key: str
    expiry: str | None
    regime: Regime
    structure: StructureSnapshot
    technical: TechnicalSnapshot
    levels: LevelSet
    volatility: VolatilitySnapshot
    option_metrics: OptionMetrics
    option_chain: OptionChainSnapshot | None
    health: HealthReport
    last_closed_candle: Candle | None = None
    candles_5m: tuple[Candle, ...] = ()
    historical_context: dict[str, Any] = field(default_factory=dict)
    news_context: dict[str, Any] = field(default_factory=dict)
    gift_context: dict[str, Any] = field(default_factory=dict)
    signal_state: SignalState = SignalState.FLAT

    def ai_payload(self) -> dict[str, Any]:
        """Compact structured JSON for the AI layer. Never raw ticks."""
        technical, volatility, metrics = self.technical, self.volatility, self.option_metrics
        nearest_support = self.levels.nearest_support(self.spot)
        nearest_resistance = self.levels.nearest_resistance(self.spot)
        return {
            "timestamp": self.timestamp.isoformat(),
            "historical_context": self.historical_context,
            "news_context": self.news_context,
            "gift_context": self.gift_context,
            "spot": round(self.spot, 2),
            "market_regime": str(self.regime),
            "market_structure": str(self.structure.structure),
            "technical": {
                "ema9": _round(technical.ema_fast),
                "ema20": _round(technical.ema_mid),
                "ema50": _round(technical.ema_slow),
                "vwap": _round(technical.vwap),
                "rsi": _round(technical.rsi),
                "macd": _round(technical.macd, 3),
                "macd_signal": _round(technical.macd_signal, 3),
                "macd_histogram": _round(technical.macd_histogram, 3),
                "atr": _round(technical.atr),
                "day_high": _round(technical.day_high),
                "day_low": _round(technical.day_low),
                "relative_volume": _round(technical.relative_volume, 2),
            },
            "levels": {
                "nearest_support": _round(nearest_support.price) if nearest_support else None,
                "nearest_support_source": nearest_support.source if nearest_support else None,
                "nearest_resistance": _round(nearest_resistance.price) if nearest_resistance else None,
                "nearest_resistance_source": nearest_resistance.source if nearest_resistance else None,
                "previous_day_high": _round(technical.previous_day_high),
                "previous_day_low": _round(technical.previous_day_low),
                "opening_range_high": _round(technical.opening_range_high),
                "opening_range_low": _round(technical.opening_range_low),
            },
            "vix": {
                "value": _round(volatility.vix),
                "change": _round(volatility.vix_change),
                "change_percent": _round(volatility.vix_change_percent, 2),
                "band": str(volatility.band),
            },
            "option_chain_summary": {
                "expiry": self.expiry,
                "atm_strike": metrics.atm_strike,
                "pcr_oi": _round(metrics.pcr_oi, 3),
                "pcr_oi_change": _round(metrics.pcr_oi_change, 3),
                "max_call_oi_strike": metrics.max_call_oi_strike,
                "max_put_oi_strike": metrics.max_put_oi_strike,
                "max_call_oi_addition_strike": metrics.max_call_oi_addition_strike,
                "max_put_oi_addition_strike": metrics.max_put_oi_addition_strike,
                "call_resistance": metrics.call_resistance,
                "put_support": metrics.put_support,
                "atm_iv": _round(metrics.atm_iv, 2),
                "atm_straddle": _round(metrics.atm_straddle),
                "bias": metrics.bias,
            },
        }


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


@dataclass(frozen=True)
class SignalDecision:
    """Deterministic layer output. Produced before the AI layer runs."""

    timestamp: datetime
    candidate: Candidate
    bullish_score: float
    bearish_score: float
    evidence: EvidenceResult
    confidence: Confidence
    reasons: tuple[str, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    # The side that cleared the score and margin thresholds but was then
    # rejected by a filter (regime, room, chase). Recorded so the blocked-signal
    # review can measure what each filter costs; never traded.
    filtered_candidate: Candidate | None = None

    @property
    def direction(self) -> Direction | None:
        if self.candidate is Candidate.CALL_CANDIDATE:
            return Direction.CALL
        if self.candidate is Candidate.PUT_CANDIDATE:
            return Direction.PUT
        return None


@dataclass(frozen=True)
class AIDecision:
    """Validated AI output. Malformed responses become NO_TRADE, never a guess."""

    decision: AIDecisionKind = AIDecisionKind.NO_TRADE
    confidence: Confidence = Confidence.LOW
    supporting_reasons: tuple[str, ...] = ()
    conflicting_reasons: tuple[str, ...] = ()
    risk_flags: tuple[str, ...] = ()
    invalidation_conditions: tuple[str, ...] = ()
    available: bool = False
    error: str = ""
    raw_valid: bool = False
    latency_seconds: float | None = None

    def agrees_with(self, direction: Direction | None) -> bool:
        if direction is Direction.CALL:
            return self.decision is AIDecisionKind.CALL_SETUP
        if direction is Direction.PUT:
            return self.decision is AIDecisionKind.PUT_SETUP
        return False


@dataclass(frozen=True)
class RiskDecision:
    """Risk verdict. `approved=False` is final and cannot be overridden."""

    approved: bool
    reasons: tuple[str, ...] = ()
    quantity: int = 0
    lots: int = 0
    risk_amount: float = 0.0
    reward_risk: float | None = None

    @property
    def summary(self) -> str:
        return "PASS" if self.approved else "BLOCKED: " + "; ".join(self.reasons)


@dataclass(frozen=True)
class ContractChoice:
    """A selected option contract plus why it beat the alternatives."""

    instrument_key: str
    trading_symbol: str
    expiry: str
    strike: float
    option_type: OptionType
    last_price: float
    bid_price: float | None
    ask_price: float | None
    spread: float | None
    spread_percent: float | None
    volume: int | None
    open_interest: float | None
    implied_volatility: float | None
    delta: float | None
    theta: float | None
    gamma: float | None = None
    vega: float | None = None
    moneyness: str = "ATM"
    score: float = 0.0
    reasons: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()


@dataclass(frozen=True)
class EntryPlan:
    """Derived from structure, ATR and levels. Never arbitrary numbers."""

    direction: Direction
    entry_zone_low: float
    entry_zone_high: float
    invalidation: float
    stop: float
    target1: float
    target2: float
    reward_risk: float
    basis: tuple[str, ...] = ()

    @property
    def risk_points(self) -> float:
        return abs(self.entry_reference - self.stop)

    @property
    def entry_reference(self) -> float:
        return (self.entry_zone_low + self.entry_zone_high) / 2.0


@dataclass
class PaperPosition:
    """A simulated position. No broker order is ever created for this."""

    position_id: str
    direction: Direction
    opened_at: datetime
    entry_spot: float
    contract: ContractChoice
    entry_premium: float
    quantity: int
    lots: int
    plan: EntryPlan
    thesis: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    confidence: Confidence = Confidence.LOW
    stop_premium: float | None = None
    highest_premium: float | None = None
    highest_spot: float | None = None
    lowest_spot: float | None = None
    trailing_stop: float | None = None
    partial_exit_done: bool = False
    remaining_quantity: int = 0
    closed_at: datetime | None = None
    exit_spot: float | None = None
    exit_premium: float | None = None
    exit_reason: ExitReason | None = None
    realised_pnl: float = 0.0
    partial_pnl: float = 0.0
    is_open: bool = True
    # Brokerage, taxes and fees paid on every order so far.
    charges: float = 0.0

    def __post_init__(self) -> None:
        if self.remaining_quantity == 0 and self.is_open:
            self.remaining_quantity = self.quantity
        if self.highest_premium is None:
            self.highest_premium = self.entry_premium
        if self.highest_spot is None:
            self.highest_spot = self.entry_spot
        if self.lowest_spot is None:
            self.lowest_spot = self.entry_spot

    def unrealised_pnl(self, premium: float | None) -> float | None:
        if premium is None:
            return None
        return (premium - self.entry_premium) * self.remaining_quantity

    def unrealised_pnl_percent(self, premium: float | None) -> float | None:
        if premium is None or not self.entry_premium:
            return None
        return (premium - self.entry_premium) / self.entry_premium * 100.0

    @property
    def gross_pnl(self) -> float:
        """Premium difference only, before charges."""
        return self.realised_pnl + self.partial_pnl

    @property
    def total_pnl(self) -> float:
        """Net of charges. This is the figure risk limits and reports use."""
        return self.gross_pnl - self.charges


@dataclass(frozen=True)
class ExitDecision:
    action: ExitAction
    reason: ExitReason | None = None
    evidence: tuple[str, ...] = ()
    fraction: float = 1.0
    hard: bool = False

    @property
    def exiting(self) -> bool:
        return self.action in (ExitAction.EXIT, ExitAction.PARTIAL_EXIT)


@dataclass(frozen=True)
class CycleResult:
    """Full outcome of one 5-minute analysis cycle, ready for the journal."""

    snapshot: MarketSnapshot
    decision: Decision
    signal: SignalDecision
    ai: AIDecision
    risk: RiskDecision | None = None
    contract: ContractChoice | None = None
    plan: EntryPlan | None = None
    exit_decision: ExitDecision | None = None
    position: PaperPosition | None = None
    alert_sent: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)
