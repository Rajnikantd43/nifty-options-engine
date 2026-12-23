"""Deterministic weighted evidence.

Each rule contributes at most its category weight to one side, and every
contribution is recorded as an individual `EvidenceItem` carrying the category,
the side, the weight and a human-readable detail string. That record is what
makes "why did the system send a PUT alert at 11:35?" answerable from the CSV
without guessing.

`bullish_score` and `bearish_score` are **sums of configured weights**. They are
not probabilities and must never be presented as such. A score of 7 against 2
means "seven weight-units of evidence one way, two the other", nothing more.
There is deliberately no conversion to a percentage anywhere in this file.
"""

from typing import Sequence

from app.config.settings import StrategyConfig
from app.indicators import structure as structure_module
from app.market_data.models import (
    EvidenceItem, EvidenceResult, MarketStructure, OIInterpretation, OptionMetrics,
    Regime, StructureSnapshot, TechnicalSnapshot, VolatilityBand, VolatilitySnapshot,
    LevelSet,
)

BULLISH = "BULLISH"
BEARISH = "BEARISH"
NEUTRAL = "NEUTRAL"

# OI unwinding only counts at strikes within this fraction of spot (2% ~ 500 NIFTY points).
UNWINDING_MAX_DISTANCE = 0.02

# RSI bands. The midline matters more than the classic 30/70 extremes for an
# intraday momentum read, so those are used for exhaustion warnings only.
_RSI_BULL_FLOOR = 55.0
_RSI_BEAR_CEILING = 45.0
_RSI_OVERBOUGHT = 78.0
_RSI_OVERSOLD = 22.0

_RELATIVE_VOLUME_CONFIRM = 1.25
_VWAP_MIN_ATR = 0.2
_LEVEL_PROXIMITY_ATR = 0.5


class _Collector:
    def __init__(self) -> None:
        self.items: list[EvidenceItem] = []

    def add(self, name: str, category: str, side: str, weight: float, detail: str) -> None:
        if weight <= 0:
            return
        self.items.append(EvidenceItem(name=name, category=category, side=side,
                                       weight=weight, detail=detail))

    def result(self) -> EvidenceResult:
        bullish = sum(item.weight for item in self.items if item.side == BULLISH)
        bearish = sum(item.weight for item in self.items if item.side == BEARISH)
        return EvidenceResult(bullish_score=bullish, bearish_score=bearish,
                              items=tuple(self.items))


def _structure_evidence(collector: _Collector, structure: StructureSnapshot,
                        regime: Regime, config: StrategyConfig) -> None:
    weight = config.weight_structure
    kind = structure.structure

    if kind is MarketStructure.HH_HL:
        collector.add("structure", "structure", BULLISH, weight,
                      "higher highs and higher lows")
    elif kind is MarketStructure.LH_LL:
        collector.add("structure", "structure", BEARISH, weight,
                      "lower highs and lower lows")
    elif kind is MarketStructure.BREAKOUT_UP:
        # A breakout in a range is a different animal from a breakout in a
        # trend. Scoring it identically is exactly the mistake to avoid.
        if regime is Regime.RANGE:
            collector.add("structure", "structure", BULLISH, weight * 0.5,
                          "closed above the swing high, but inside a range regime")
        else:
            collector.add("structure", "structure", BULLISH, weight,
                          "bullish breakout above the last swing high")
    elif kind is MarketStructure.BREAKOUT_DOWN:
        if regime is Regime.RANGE:
            collector.add("structure", "structure", BEARISH, weight * 0.5,
                          "closed below the swing low, but inside a range regime")
        else:
            collector.add("structure", "structure", BEARISH, weight,
                          "bearish breakdown below the last swing low")
    elif kind is MarketStructure.RANGE:
        collector.add("structure", "structure", NEUTRAL, weight,
                      "range-bound structure offers no directional edge")
    else:
        collector.add("structure", "structure", NEUTRAL, weight,
                      "structure is unclear")

    if structure.failed_breakout and config.directional_fixes:
        # The direction that failed is measured, not guessed from the overall structure.
        if structure.failed_breakout_up:
            collector.add("failed breakout", "structure", BEARISH, weight * 0.5,
                          "price traded above a swing high and closed back below it")
        if structure.failed_breakout_down:
            collector.add("failed breakdown", "structure", BULLISH, weight * 0.5,
                          "price traded below a swing low and closed back above it")
    elif structure.failed_breakout:
        # A failed breakout argues against the direction it failed in.
        side = BEARISH if kind in (MarketStructure.BREAKOUT_UP, MarketStructure.HH_HL) else BULLISH
        collector.add("failed breakout", "structure", side, weight * 0.5,
                      "price traded beyond a swing level and closed back inside")


def _vwap_evidence(collector: _Collector, technical: TechnicalSnapshot,
                   config: StrategyConfig) -> None:
    distance = technical.distance_from_vwap_atr
    if technical.vwap is None or distance is None:
        collector.add("vwap", "vwap", NEUTRAL, config.weight_vwap, "VWAP unavailable")
        return
    # An index has no traded volume, so this is an anchored mean typical price.
    label = "VWAP" if technical.vwap_volume_weighted else "anchored average price"
    if distance > _VWAP_MIN_ATR:
        collector.add("vwap", "vwap", BULLISH, config.weight_vwap,
                      f"price is {distance:.2f} ATR above {label}")
    elif distance < -_VWAP_MIN_ATR:
        collector.add("vwap", "vwap", BEARISH, config.weight_vwap,
                      f"price is {abs(distance):.2f} ATR below {label}")
    else:
        collector.add("vwap", "vwap", NEUTRAL, config.weight_vwap,
                      f"price is pinned to {label}")


def _ema_evidence(collector: _Collector, technical: TechnicalSnapshot,
                  config: StrategyConfig) -> None:
    fast, mid, slow = technical.ema_fast, technical.ema_mid, technical.ema_slow
    if fast is None or mid is None or slow is None:
        collector.add("ema alignment", "ema", NEUTRAL, config.weight_ema,
                      "moving averages unavailable")
        return
    if fast > mid > slow:
        collector.add("ema alignment", "ema", BULLISH, config.weight_ema,
                      f"EMA{config.ema_fast} > EMA{config.ema_mid} > EMA{config.ema_slow}")
    elif fast < mid < slow:
        collector.add("ema alignment", "ema", BEARISH, config.weight_ema,
                      f"EMA{config.ema_fast} < EMA{config.ema_mid} < EMA{config.ema_slow}")
    else:
        collector.add("ema alignment", "ema", NEUTRAL, config.weight_ema,
                      "moving averages are not aligned")


def _momentum_evidence(collector: _Collector, technical: TechnicalSnapshot,
                       config: StrategyConfig) -> None:
    weight = config.weight_momentum
    rsi = technical.rsi
    macd = technical.macd
    signal = technical.macd_signal
    histogram = technical.macd_histogram

    macd_side = NEUTRAL
    if macd is not None and signal is not None:
        if macd > signal and (histogram or 0.0) > 0:
            macd_side = BULLISH
        elif macd < signal and (histogram or 0.0) < 0:
            macd_side = BEARISH

    rsi_side = NEUTRAL
    if rsi is not None:
        if rsi >= _RSI_BULL_FLOOR:
            rsi_side = BULLISH
        elif rsi <= _RSI_BEAR_CEILING:
            rsi_side = BEARISH

    if macd_side == rsi_side and macd_side != NEUTRAL:
        detail = (f"MACD above signal and RSI {rsi:.1f}" if macd_side == BULLISH
                  else f"MACD below signal and RSI {rsi:.1f}")
        collector.add("momentum", "momentum", macd_side, weight, detail)
    elif macd_side != NEUTRAL and rsi_side == NEUTRAL:
        collector.add("momentum", "momentum", macd_side, weight * 0.5,
                      "MACD is directional but RSI is mid-range")
    elif rsi_side != NEUTRAL and macd_side == NEUTRAL:
        collector.add("momentum", "momentum", rsi_side, weight * 0.5,
                      f"RSI {rsi:.1f} is directional but MACD is flat")
    else:
        collector.add("momentum", "momentum", NEUTRAL, weight,
                      "MACD and RSI disagree or are flat")

    # Exhaustion is recorded as counter-evidence, not as a reversal signal.
    if rsi is not None and rsi >= _RSI_OVERBOUGHT:
        collector.add("rsi exhaustion", "momentum", BEARISH, weight * 0.5,
                      f"RSI {rsi:.1f} is stretched")
    elif rsi is not None and rsi <= _RSI_OVERSOLD:
        collector.add("rsi exhaustion", "momentum", BULLISH, weight * 0.5,
                      f"RSI {rsi:.1f} is stretched")


def _volume_evidence(collector: _Collector, technical: TechnicalSnapshot,
                     structure: StructureSnapshot, config: StrategyConfig) -> None:
    relative = technical.relative_volume
    if relative is None:
        # The primary instrument is an index and publishes no volume. Saying so
        # is more useful than silently omitting the category.
        collector.add("volume", "volume", NEUTRAL, config.weight_volume,
                      "no traded volume is published for this instrument")
        return
    if relative < _RELATIVE_VOLUME_CONFIRM:
        collector.add("volume", "volume", NEUTRAL, config.weight_volume,
                      f"relative volume {relative:.2f} does not confirm")
        return
    if structure_module.is_bullish(structure.structure):
        collector.add("volume", "volume", BULLISH, config.weight_volume,
                      f"relative volume {relative:.2f} confirms the bullish structure")
    elif structure_module.is_bearish(structure.structure):
        collector.add("volume", "volume", BEARISH, config.weight_volume,
                      f"relative volume {relative:.2f} confirms the bearish structure")
    else:
        collector.add("volume", "volume", NEUTRAL, config.weight_volume,
                      f"relative volume {relative:.2f} without a directional structure")


def _option_chain_evidence(collector: _Collector, metrics: OptionMetrics,
                           spot: float, config: StrategyConfig) -> None:
    weight = config.weight_option_chain
    if metrics.atm_strike is None:
        collector.add("option chain", "option_chain", NEUTRAL, weight,
                      "option chain unavailable")
        return

    if metrics.bias == "BULLISH":
        collector.add("option chain", "option_chain", BULLISH, weight,
                      "; ".join(metrics.bias_reasons[:2]) or "bullish OI structure")
    elif metrics.bias == "BEARISH":
        collector.add("option chain", "option_chain", BEARISH, weight,
                      "; ".join(metrics.bias_reasons[:2]) or "bearish OI structure")
    else:
        collector.add("option chain", "option_chain", NEUTRAL, weight,
                      "; ".join(metrics.bias_reasons[:2]) or "no decisive OI shift")

    # Walls are structural, so they get their own half-weight entry.
    if metrics.put_support is not None and metrics.put_support < spot:
        collector.add("put OI support", "option_chain", BULLISH, weight * 0.5,
                      f"heaviest put open interest at {metrics.put_support:.0f} below spot")
    if metrics.call_resistance is not None and metrics.call_resistance > spot:
        collector.add("call OI resistance", "option_chain", BEARISH, weight * 0.5,
                      f"heaviest call open interest at {metrics.call_resistance:.0f} above spot")

    # Unwinding on one side removes an obstacle on that side. 23 Nov: only strikes near spot
    # count, and the NEAREST one is reported (20 Nov cited a put strike 5,450 points away).
    reach = spot * UNWINDING_MAX_DISTANCE
    if metrics.call_unwinding_strikes:
        above = [strike for strike in metrics.call_unwinding_strikes if spot <= strike <= spot + reach]
        if above:
            collector.add("call unwinding", "option_chain", BULLISH, weight * 0.25,
                          f"call open interest is unwinding at {min(above):.0f}")
    if metrics.put_unwinding_strikes:
        below = [strike for strike in metrics.put_unwinding_strikes if spot - reach <= strike <= spot]
        if below:
            collector.add("put unwinding", "option_chain", BEARISH, weight * 0.25,
                          f"put open interest is unwinding at {max(below):.0f}")


def _volatility_evidence(collector: _Collector, volatility: VolatilitySnapshot,
                         config: StrategyConfig) -> None:
    weight = config.weight_volatility
    band = volatility.band
    if band is VolatilityBand.UNKNOWN:
        collector.add("volatility", "volatility", NEUTRAL, weight,
                      "volatility could not be classified")
        return
    if band is VolatilityBand.EXTREME:
        # Extreme volatility argues against taking either side, so it is
        # recorded on both, cancelling out in the score while staying visible.
        collector.add("volatility", "volatility", BEARISH, weight,
                      "extreme volatility argues against a directional entry")
        collector.add("volatility", "volatility", BULLISH, weight,
                      "extreme volatility argues against a directional entry")
        return
    if band is VolatilityBand.NORMAL:
        collector.add("volatility", "volatility", NEUTRAL, weight,
                      "volatility is in the normal band, which supports either side")
        return
    detail = ("elevated volatility widens stops and favours caution"
              if band is VolatilityBand.HIGH
              else "low volatility favours range behaviour over breakouts")
    collector.add("volatility", "volatility", NEUTRAL, weight, detail)


def _levels_evidence(collector: _Collector, levels: LevelSet, spot: float,
                     technical: TechnicalSnapshot, config: StrategyConfig) -> None:
    weight = config.weight_levels
    atr = technical.atr
    if atr is None or atr <= 0:
        collector.add("levels", "levels", NEUTRAL, weight, "ATR unavailable for level scaling")
        return

    support = levels.nearest_support(spot)
    resistance = levels.nearest_resistance(spot)
    proximity = atr * _LEVEL_PROXIMITY_ATR

    # Room to the next obstacle is what makes a trade worth taking.
    if resistance is not None and support is not None:
        room_up = resistance.price - spot
        room_down = spot - support.price
        if room_up > room_down * 1.5:
            collector.add("levels", "levels", BULLISH, weight,
                          f"{room_up:.0f} points to {resistance.source} above, "
                          f"{room_down:.0f} to {support.source} below")
        elif room_down > room_up * 1.5:
            collector.add("levels", "levels", BEARISH, weight,
                          f"{room_down:.0f} points to {support.source} below, "
                          f"{room_up:.0f} to {resistance.source} above")
        else:
            collector.add("levels", "levels", NEUTRAL, weight,
                          "spot sits mid-way between the nearest levels")
    else:
        collector.add("levels", "levels", NEUTRAL, weight,
                      "not enough levels to judge available room")

    if resistance is not None and resistance.price - spot <= proximity:
        collector.add("resistance overhead", "levels", BEARISH, weight * 0.5,
                      f"{resistance.source} at {resistance.price:.0f} is immediately overhead")
    if support is not None and spot - support.price <= proximity:
        collector.add("support underfoot", "levels", BULLISH, weight * 0.5,
                      f"{support.source} at {support.price:.0f} is immediately below")


def evaluate(spot: float, technical: TechnicalSnapshot, structure: StructureSnapshot,
             levels: LevelSet, volatility: VolatilitySnapshot,
             option_metrics: OptionMetrics, regime: Regime,
             config: StrategyConfig) -> EvidenceResult:
    """Score every category and return the individual items alongside the totals."""
    collector = _Collector()
    _structure_evidence(collector, structure, regime, config)
    _vwap_evidence(collector, technical, config)
    _ema_evidence(collector, technical, config)
    _momentum_evidence(collector, technical, config)
    _volume_evidence(collector, technical, structure, config)
    _option_chain_evidence(collector, option_metrics, spot, config)
    _volatility_evidence(collector, volatility, config)
    _levels_evidence(collector, levels, spot, technical, config)
    return collector.result()


def summarise(items: Sequence[EvidenceItem], side: str, limit: int = 6) -> tuple[str, ...]:
    """Highest-weight evidence for one side, for the alert body."""
    chosen = sorted((item for item in items if item.side == side),
                    key=lambda item: item.weight, reverse=True)
    return tuple(item.as_text() for item in chosen[:limit])
