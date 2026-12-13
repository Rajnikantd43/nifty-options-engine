"""Volatility classification and market regime.

Regime is decided *before* any directional analysis, because the same evidence
means different things in different conditions. A close above the last swing
high is a breakout in a trending market and a range-high rejection candidate in
a range; the signal engine consults the regime to decide which.

All thresholds are configurable and none of them are claimed to be validated.
They are starting points to be tested against the CSV journal this system
writes, which is the whole reason the journal exists.
"""

from typing import Sequence

from app.config.settings import StrategyConfig
from app.indicators import structure as structure_module
from app.market_data.models import (
    Candle, MarketStructure, Regime, StructureSnapshot, TechnicalSnapshot,
    VolatilityBand, VolatilitySnapshot,
)

# An EMA stack must be separated by at least this fraction of ATR before it
# counts as a trend rather than three lines tangled together.
_EMA_SEPARATION_ATR = 0.15
# Price must sit this far from VWAP, in ATR, to count as directional pressure.
_VWAP_TREND_ATR = 0.25


def classify_volatility(vix: float | None, vix_change: float | None,
                        vix_change_percent: float | None,
                        vix_short_term_change: float | None,
                        atr: float | None, spot: float | None,
                        atm_iv: float | None,
                        config: StrategyConfig, *,
                        vix_percentile: float | None = None,
                        vix_history_days: int = 0) -> VolatilitySnapshot:
    """Band the current volatility using VIX, ATR and option IV together."""
    reasons: list[str] = []
    atr_percent = None
    if atr is not None and spot:
        atr_percent = atr / spot * 100.0

    band = VolatilityBand.UNKNOWN
    if vix is not None:
        if vix >= config.vix_extreme:
            band = VolatilityBand.EXTREME
            reasons.append(f"India VIX {vix:.2f} at or above the extreme threshold {config.vix_extreme:.1f}")
        elif vix >= config.vix_high:
            band = VolatilityBand.HIGH
            reasons.append(f"India VIX {vix:.2f} above the high threshold {config.vix_high:.1f}")
        elif vix <= config.vix_low:
            band = VolatilityBand.LOW
            reasons.append(f"India VIX {vix:.2f} at or below the low threshold {config.vix_low:.1f}")
        else:
            band = VolatilityBand.NORMAL
            reasons.append(f"India VIX {vix:.2f} within the normal band")
    elif atr_percent is not None:
        # VIX unavailable: fall back to realised volatility, and say so, so the
        # classification is never mistaken for a VIX reading.
        if atr_percent >= 0.55:
            band = VolatilityBand.HIGH
        elif atr_percent <= 0.15:
            band = VolatilityBand.LOW
        else:
            band = VolatilityBand.NORMAL
        reasons.append(f"India VIX unavailable; classified from ATR {atr_percent:.2f}% of spot")
    else:
        reasons.append("neither India VIX nor ATR available")

    # A sharp intraday VIX spike is an event risk regardless of the absolute level.
    if vix_change_percent is not None and vix_change_percent >= 12.0:
        if band in (VolatilityBand.LOW, VolatilityBand.NORMAL):
            band = VolatilityBand.HIGH
        reasons.append(f"India VIX up {vix_change_percent:.1f}% on the day")

    if atm_iv is not None:
        reasons.append(f"ATM implied volatility {atm_iv:.1f}%")
    if vix_percentile is not None:
        reasons.append(f"India VIX is above {vix_percentile:.0f}% of the last "
                       f"{vix_history_days} daily closes (IV rank)")

    return VolatilitySnapshot(
        vix=vix, vix_change=vix_change, vix_change_percent=vix_change_percent,
        vix_short_term_change=vix_short_term_change,
        atr=atr, atr_percent=atr_percent, atm_iv=atm_iv,
        band=band, reasons=tuple(reasons),
        vix_percentile=vix_percentile, vix_history_days=vix_history_days,
    )


def _ema_stack(technical: TechnicalSnapshot, atr: float | None) -> int:
    """+1 bullish stack, -1 bearish stack, 0 tangled or unavailable."""
    fast, mid, slow = technical.ema_fast, technical.ema_mid, technical.ema_slow
    if fast is None or mid is None or slow is None:
        return 0
    separation = _EMA_SEPARATION_ATR * (atr or 0.0)
    if fast - mid > separation and mid - slow > separation:
        return 1
    if mid - fast > separation and slow - mid > separation:
        return -1
    return 0


def classify(technical: TechnicalSnapshot, structure: StructureSnapshot,
             volatility: VolatilitySnapshot, candles: Sequence[Candle],
             config: StrategyConfig) -> tuple[Regime, list[str]]:
    """Classify the regime, returning the reasons alongside it."""
    reasons: list[str] = []

    if not technical.ready:
        return Regime.UNCERTAIN, ["indicators are still warming up"]

    atr = technical.atr
    stack = _ema_stack(technical, atr)
    if stack > 0:
        reasons.append("EMA stack is bullish and separated")
    elif stack < 0:
        reasons.append("EMA stack is bearish and separated")
    else:
        reasons.append("EMA stack is tangled")

    vwap_side = 0
    if technical.distance_from_vwap_atr is not None:
        if technical.distance_from_vwap_atr > _VWAP_TREND_ATR:
            vwap_side = 1
            reasons.append("price is holding above VWAP")
        elif technical.distance_from_vwap_atr < -_VWAP_TREND_ATR:
            vwap_side = -1
            reasons.append("price is holding below VWAP")
        else:
            reasons.append("price is pinned to VWAP")

    trending_structure = 0
    if structure_module.is_bullish(structure.structure):
        trending_structure = 1
    elif structure_module.is_bearish(structure.structure):
        trending_structure = -1
    reasons.append(f"structure is {structure.structure}")

    # Extreme volatility dominates: position sizing and stops stop being
    # meaningful before direction does.
    if volatility.band is VolatilityBand.EXTREME:
        reasons.append("volatility is extreme, which overrides directional classification")
        return Regime.HIGH_VOLATILITY, reasons

    score = stack + vwap_side + trending_structure
    if score >= 2:
        return Regime.TRENDING_UP, reasons
    if score <= -2:
        return Regime.TRENDING_DOWN, reasons

    if structure.structure is MarketStructure.RANGE or structure.consolidating:
        reasons.append("swings are two-sided inside a contained range")
        if volatility.band is VolatilityBand.LOW:
            return Regime.LOW_VOLATILITY, reasons
        return Regime.RANGE, reasons

    if volatility.band is VolatilityBand.HIGH:
        return Regime.HIGH_VOLATILITY, reasons
    if volatility.band is VolatilityBand.LOW:
        return Regime.LOW_VOLATILITY, reasons

    reasons.append("signals conflict without forming a regime")
    return Regime.UNCERTAIN, reasons


def favours_trend_following(regime: Regime) -> bool:
    return regime in (Regime.TRENDING_UP, Regime.TRENDING_DOWN)


def is_hostile(regime: Regime) -> bool:
    """Regimes in which a fresh directional entry is discouraged."""
    return regime in (Regime.UNCERTAIN, Regime.HIGH_VOLATILITY)
