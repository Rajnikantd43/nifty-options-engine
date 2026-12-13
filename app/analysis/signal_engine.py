"""The deterministic decision layer: CALL_CANDIDATE, PUT_CANDIDATE or NO_TRADE.

This runs before the AI layer and before the risk engine. It is comfortable
doing nothing: NO_TRADE is a first-class outcome, not a fallback. Nothing forces
a direction merely because five minutes have elapsed.

`confidence` here describes the **strength and consistency of the evidence**,
not a probability of profit. HIGH means the winning side cleared its threshold
by a wide margin with little contradiction. It does not mean the trade is likely
to work, and no code in this project converts it into a percentage.
"""

from datetime import datetime
from typing import Sequence

from app.analysis import evidence as evidence_module
from app.config.settings import Settings
from app.market_data.models import (
    Candidate, Confidence, EvidenceResult, HealthReport, MarketStructure,
    OptionMetrics, Regime, SignalDecision, SignalState, StructureSnapshot,
    TechnicalSnapshot, VolatilityBand, VolatilitySnapshot, LevelSet,
)

# A range must be at least this many ATR wide before a directional trade inside
# it has anywhere to go.
_MIN_RANGE_ATR = 1.2
# Minimum room, in ATR, to the nearest opposing level.
_MIN_ROOM_ATR = 0.8
# Converts annualised implied volatility to a one-session move.
_TRADING_DAYS_SQRT = 252 ** 0.5


def _gate_checks(
    settings: Settings,
    technical: TechnicalSnapshot,
    structure: StructureSnapshot,
    volatility: VolatilitySnapshot,
    option_metrics: OptionMetrics,
    regime: Regime,
    health: HealthReport,
) -> list[str]:
    """Conditions that force NO_TRADE regardless of the evidence score."""
    blocks: list[str] = []

    if not health.may_signal:
        blocks.extend(health.blocking_reasons)

    if not technical.ready:
        blocks.append("indicators have not warmed up: " + ", ".join(technical.missing[:3]))

    if option_metrics.atm_strike is None:
        blocks.append("option chain unavailable")

    if volatility.band is VolatilityBand.EXTREME:
        blocks.append(f"volatility is EXTREME ({volatility.reasons[0] if volatility.reasons else 'abnormal'})")

    if regime is Regime.UNCERTAIN:
        blocks.append("market regime is UNCERTAIN")

    if structure.structure is MarketStructure.UNCLEAR:
        blocks.append("market structure is UNCLEAR")

    atr = technical.atr
    if atr is None or atr <= 0:
        blocks.append("ATR unavailable, so risk cannot be sized")
    elif structure.range_high is not None and structure.range_low is not None:
        span = structure.range_high - structure.range_low
        if span < atr * _MIN_RANGE_ATR:
            blocks.append(
                f"range {span:.0f} points is narrow against ATR {atr:.0f}")

    return blocks


def _room_check(levels: LevelSet, spot: float, atr: float | None,
                candidate: Candidate, min_room_atr: float = _MIN_ROOM_ATR) -> str | None:
    """Reject a direction with no room to the first opposing level."""
    if atr is None or atr <= 0:
        return None
    if candidate is Candidate.CALL_CANDIDATE:
        resistance = levels.nearest_resistance(spot)
        if resistance is not None and (resistance.price - spot) < atr * min_room_atr:
            return (f"only {resistance.price - spot:.0f} points to {resistance.source} "
                    f"at {resistance.price:.0f}")
    elif candidate is Candidate.PUT_CANDIDATE:
        support = levels.nearest_support(spot)
        if support is not None and (spot - support.price) < atr * min_room_atr:
            return (f"only {spot - support.price:.0f} points to {support.source} "
                    f"at {support.price:.0f}")
    return None


def expected_daily_move(spot: float, option_metrics: OptionMetrics,
                        volatility: VolatilitySnapshot) -> tuple[float | None, str]:
    """One-standard-deviation one-day move implied by the options market.

    ATM implied volatility is annualised, so a single session's expected move
    is spot x IV / sqrt(252). India VIX is the fallback; with neither, None.
    """
    if option_metrics.atm_iv is not None and option_metrics.atm_iv > 0:
        iv, source = option_metrics.atm_iv, "ATM IV"
    elif volatility.vix is not None and volatility.vix > 0:
        iv, source = volatility.vix, "India VIX"
    else:
        return None, ""
    return spot * iv / 100.0 / _TRADING_DAYS_SQRT, source


def _chase_check(spot: float, technical: TechnicalSnapshot,
                 option_metrics: OptionMetrics, volatility: VolatilitySnapshot,
                 candidate: Candidate, limit: float, pullback_atr: float) -> str | None:
    """Reject chasing the extreme of a day that has already run its course.

    Once the day has covered more than `limit` times its implied one-day move
    in the trade's direction, a fresh entry is allowed only after a pullback of
    `pullback_atr` ATR from the day's extreme. Trend days do continue, so an
    extended day alone is no reason to stand aside; buying the very high of
    one, however, pays the most premium at the point where a routine
    retracement does the most damage.
    """
    if limit <= 0:
        return None
    atr = technical.atr
    expected, source = expected_daily_move(spot, option_metrics, volatility)
    if expected is None or expected <= 0 or atr is None or atr <= 0:
        return None
    if (candidate is Candidate.CALL_CANDIDATE and technical.day_low is not None
            and technical.day_high is not None):
        travelled, anchor = spot - technical.day_low, "low"
        pullback, extreme = technical.day_high - spot, "high"
    elif (candidate is Candidate.PUT_CANDIDATE and technical.day_high is not None
            and technical.day_low is not None):
        travelled, anchor = technical.day_high - spot, "high"
        pullback, extreme = spot - technical.day_low, "low"
    else:
        return None
    used = travelled / expected
    if used <= limit or pullback >= atr * pullback_atr:
        return None
    return (f"chasing an extended move: {travelled:.0f} points from the day's {anchor} "
            f"is {used:.2f}x the {expected:.0f}-point expected daily move ({source}), "
            f"and spot is only {pullback / atr:.2f} ATR from the day's {extreme} "
            f"(wait for a {pullback_atr:.2f} ATR pullback)")


def _regime_alignment(regime: Regime, candidate: Candidate) -> str | None:
    """Reject a direction that fights a clearly established opposite trend."""
    if candidate is Candidate.CALL_CANDIDATE and regime is Regime.TRENDING_DOWN:
        return "a call setup contradicts a TRENDING_DOWN regime"
    if candidate is Candidate.PUT_CANDIDATE and regime is Regime.TRENDING_UP:
        return "a put setup contradicts a TRENDING_UP regime"
    return None


def _confidence(winning: float, losing: float, settings: Settings,
                regime: Regime) -> Confidence:
    """Evidence strength and consistency. NOT a probability of profit."""
    strategy = settings.strategy
    margin = winning - losing
    strong_score = winning >= strategy.signal_min_score * 1.4
    strong_margin = margin >= strategy.signal_min_margin * 1.6

    if strong_score and strong_margin and regime in (Regime.TRENDING_UP, Regime.TRENDING_DOWN):
        return Confidence.HIGH
    if margin >= strategy.signal_min_margin * 1.2:
        return Confidence.MODERATE
    return Confidence.LOW


def evaluate(
    timestamp: datetime,
    spot: float,
    technical: TechnicalSnapshot,
    structure: StructureSnapshot,
    levels: LevelSet,
    volatility: VolatilitySnapshot,
    option_metrics: OptionMetrics,
    regime: Regime,
    health: HealthReport,
    settings: Settings,
    signal_state: SignalState = SignalState.FLAT,
) -> SignalDecision:
    """Produce the deterministic candidate for this closed 5-minute candle."""
    result = evidence_module.evaluate(
        spot=spot, technical=technical, structure=structure, levels=levels,
        volatility=volatility, option_metrics=option_metrics, regime=regime,
        config=settings.strategy,
    )

    blocks = _gate_checks(settings, technical, structure, volatility,
                          option_metrics, regime, health)
    if blocks:
        return SignalDecision(
            timestamp=timestamp, candidate=Candidate.NO_TRADE,
            bullish_score=result.bullish_score, bearish_score=result.bearish_score,
            evidence=result, confidence=Confidence.LOW,
            reasons=("no trade: " + blocks[0],), blocking_reasons=tuple(blocks),
        )

    strategy = settings.strategy
    bullish, bearish = result.bullish_score, result.bearish_score

    if bullish >= bearish:
        candidate = Candidate.CALL_CANDIDATE
        winning, losing = bullish, bearish
    else:
        candidate = Candidate.PUT_CANDIDATE
        winning, losing = bearish, bullish

    reasons: list[str] = []
    rejections: list[str] = []

    if winning < strategy.signal_min_score:
        rejections.append(
            f"score {winning:.1f} below the minimum {strategy.signal_min_score:.1f}")
    if winning - losing < strategy.signal_min_margin:
        rejections.append(
            f"margin {winning - losing:.1f} below the minimum {strategy.signal_min_margin:.1f}"
            " (evidence conflicts)")

    alignment = _regime_alignment(regime, candidate)
    if alignment:
        rejections.append(alignment)

    breakout = ((candidate is Candidate.CALL_CANDIDATE and structure.structure is MarketStructure.BREAKOUT_UP)
                or (candidate is Candidate.PUT_CANDIDATE and structure.structure is MarketStructure.BREAKOUT_DOWN))
    room = _room_check(levels, spot, technical.atr, candidate,
                       strategy.breakout_min_room_atr if breakout else _MIN_ROOM_ATR)
    if room:
        rejections.append(f"insufficient room: {room}")

    extended = _chase_check(spot, technical, option_metrics, volatility, candidate,
                            strategy.max_expected_move_used,
                            strategy.extended_pullback_atr)
    if extended:
        rejections.append(extended)

    if rejections:
        # Only a setup the evidence alone would have taken is worth a what-if;
        # a weak or conflicted score was never a trade to begin with.
        passed_evidence = (winning >= strategy.signal_min_score
                           and winning - losing >= strategy.signal_min_margin)
        return SignalDecision(
            timestamp=timestamp, candidate=Candidate.NO_TRADE,
            bullish_score=bullish, bearish_score=bearish, evidence=result,
            confidence=Confidence.LOW,
            reasons=tuple(f"no trade: {item}" for item in rejections),
            blocking_reasons=tuple(rejections),
            filtered_candidate=candidate if passed_evidence else None,
        )

    side = evidence_module.BULLISH if candidate is Candidate.CALL_CANDIDATE else evidence_module.BEARISH
    reasons.extend(evidence_module.summarise(result.items, side, limit=4))

    return SignalDecision(
        timestamp=timestamp, candidate=candidate,
        bullish_score=bullish, bearish_score=bearish, evidence=result,
        confidence=_confidence(winning, losing, settings, regime),
        reasons=tuple(reasons),
    )


def supporting_and_conflicting(decision: SignalDecision) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Evidence for and against the chosen direction, for the alert body."""
    if decision.candidate is Candidate.CALL_CANDIDATE:
        support, conflict = evidence_module.BULLISH, evidence_module.BEARISH
    elif decision.candidate is Candidate.PUT_CANDIDATE:
        support, conflict = evidence_module.BEARISH, evidence_module.BULLISH
    else:
        return (), tuple(decision.blocking_reasons)
    return (evidence_module.summarise(decision.evidence.items, support),
            evidence_module.summarise(decision.evidence.items, conflict))


def material_change(previous: SignalDecision | None,
                    current: SignalDecision,
                    settings: Settings) -> bool:
    """Whether `current` differs enough from `previous` to warrant a new alert.

    Used by the alert manager so an unchanged setup is not re-sent every five
    minutes. A direction change, a confidence upgrade, or a meaningful score
    move all count; drifting noise does not.
    """
    if previous is None:
        return True
    if previous.candidate is not current.candidate:
        return True
    if previous.confidence is not current.confidence:
        return True
    threshold = max(settings.strategy.signal_min_margin * 0.5, 1.0)
    moved = (abs(current.bullish_score - previous.bullish_score) >= threshold
             or abs(current.bearish_score - previous.bearish_score) >= threshold)
    return moved
