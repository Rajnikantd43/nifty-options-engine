"""Support and resistance from several independent sources.

Levels are not equal. Each carries a weight reflecting how much confirmation it
has, and an `evidence` string recording where it came from, so an alert can
always explain which level it was reasoning about.

Weights are intentionally coarse and ordinal, not calibrated probabilities.
They rank levels against each other and nothing more.
"""

from typing import Sequence

from app.config.settings import Settings
from app.market_data.models import (
    Level, LevelSet, OptionMetrics, StructureSnapshot, Swing, TechnicalSnapshot,
)

# Source weights, highest first. Previous-day and option-chain levels are
# visible to the whole market, which is why they rank above intraday swings.
WEIGHT_PREVIOUS_DAY = 3.0
WEIGHT_OPTION_CHAIN = 3.0
WEIGHT_DAY_EXTREME = 2.5
WEIGHT_OPENING_RANGE = 2.0
WEIGHT_SWING = 1.5
WEIGHT_ROUND_NUMBER = 1.0

# A round number only earns a level when it is close enough to matter.
ROUND_NUMBER_STEP = 100.0
ROUND_NUMBER_MAX_ATR = 1.5


def _add(levels: list[Level], price: float | None, kind: str, source: str,
         weight: float, evidence: str) -> None:
    if price is None or price <= 0:
        return
    levels.append(Level(price=float(price), kind=kind, source=source,
                        weight=weight, evidence=evidence))


def _merge(levels: Sequence[Level], tolerance: float) -> tuple[Level, ...]:
    """Collapse levels that sit within `tolerance`, summing their weight.

    Confluence is the point: a previous-day high that coincides with a heavy
    call-OI strike should outrank either on its own.
    """
    if not levels:
        return ()
    ordered = sorted(levels, key=lambda item: item.price)
    merged: list[Level] = []
    group: list[Level] = [ordered[0]]

    def flush(members: list[Level]) -> None:
        if not members:
            return
        if len(members) == 1:
            merged.append(members[0])
            return
        total = sum(item.weight for item in members)
        price = sum(item.price * item.weight for item in members) / total
        # A merged level keeps the kind of its heaviest contributor.
        dominant = max(members, key=lambda item: item.weight)
        merged.append(Level(
            price=price, kind=dominant.kind,
            source=" + ".join(dict.fromkeys(item.source for item in members)),
            weight=total,
            evidence="; ".join(item.evidence for item in members),
        ))

    for level in ordered[1:]:
        if tolerance > 0 and abs(level.price - group[-1].price) <= tolerance:
            group.append(level)
        else:
            flush(group)
            group = [level]
    flush(group)
    return tuple(merged)


def _unbroken_highs(swings: Sequence[Swing]) -> list[Swing]:
    """Swing highs that no later swing high has exceeded.

    Scanning from the newest backwards and keeping the running maximum leaves
    exactly the highs that are still unbroken.
    """
    kept: list[Swing] = []
    running = float("-inf")
    for swing in reversed(swings):
        if swing.price >= running:
            kept.append(swing)
            running = swing.price
    return list(reversed(kept))


def _unbroken_lows(swings: Sequence[Swing]) -> list[Swing]:
    """Swing lows that no later swing low has undercut."""
    kept: list[Swing] = []
    running = float("inf")
    for swing in reversed(swings):
        if swing.price <= running:
            kept.append(swing)
            running = swing.price
    return list(reversed(kept))


def build(spot: float, technical: TechnicalSnapshot, structure: StructureSnapshot,
          option_metrics: OptionMetrics, settings: Settings) -> LevelSet:
    """Assemble every available level, classify it against spot, and merge."""
    levels: list[Level] = []
    atr = technical.atr or 0.0

    def kind_for(price: float | None) -> str:
        if price is None:
            return "SUPPORT"
        return "SUPPORT" if price < spot else "RESISTANCE"

    _add(levels, technical.previous_day_high, kind_for(technical.previous_day_high),
         "previous day high", WEIGHT_PREVIOUS_DAY, "previous session high")
    _add(levels, technical.previous_day_low, kind_for(technical.previous_day_low),
         "previous day low", WEIGHT_PREVIOUS_DAY, "previous session low")
    _add(levels, technical.previous_day_close, kind_for(technical.previous_day_close),
         "previous day close", WEIGHT_OPENING_RANGE, "previous session close")

    # The day's own extreme is only a level while price is away from it. When
    # spot IS the day high, that high is not overhead resistance — it is the
    # current price, and treating it as an obstacle would make every breakout to
    # a new high look like it had nowhere to go.
    reached = max(atr * 0.25, settings.instruments.strike_step * 0.05)
    if technical.day_high is not None and spot < technical.day_high - reached:
        _add(levels, technical.day_high, "RESISTANCE",
             "day high", WEIGHT_DAY_EXTREME, "intraday high so far")
    if technical.day_low is not None and spot > technical.day_low + reached:
        _add(levels, technical.day_low, "SUPPORT",
             "day low", WEIGHT_DAY_EXTREME, "intraday low so far")

    _add(levels, technical.opening_range_high, kind_for(technical.opening_range_high),
         "opening range high",
         WEIGHT_OPENING_RANGE, f"high of the first {settings.strategy.opening_range_minutes} minutes")
    _add(levels, technical.opening_range_low, kind_for(technical.opening_range_low),
         "opening range low",
         WEIGHT_OPENING_RANGE, f"low of the first {settings.strategy.opening_range_minutes} minutes")

    # Intraday swings, but only the ones price has not already traded through.
    # In an uptrend every earlier swing high has been exceeded, so treating them
    # as overhead resistance would show no room to run on exactly the setups the
    # strategy is looking for. A superseded high is a broken level, not a cap.
    for swing in _unbroken_highs(structure.swing_highs)[-3:]:
        _add(levels, swing.price, kind_for(swing.price), "swing high",
             WEIGHT_SWING, f"confirmed swing high at {swing.timestamp:%H:%M}")
    for swing in _unbroken_lows(structure.swing_lows)[-3:]:
        _add(levels, swing.price, kind_for(swing.price), "swing low",
             WEIGHT_SWING, f"confirmed swing low at {swing.timestamp:%H:%M}")

    # Option-chain OI concentrations. Heavy call OI above spot tends to cap;
    # heavy put OI below tends to cushion. Treated as evidence, not certainty.
    if option_metrics.call_resistance is not None:
        _add(levels, option_metrics.call_resistance, "RESISTANCE",
             "call OI concentration", WEIGHT_OPTION_CHAIN,
             f"largest call open interest at {option_metrics.call_resistance:.0f}")
    if option_metrics.put_support is not None:
        _add(levels, option_metrics.put_support, "SUPPORT",
             "put OI concentration", WEIGHT_OPTION_CHAIN,
             f"largest put open interest at {option_metrics.put_support:.0f}")
    if option_metrics.max_call_oi_addition_strike is not None:
        _add(levels, option_metrics.max_call_oi_addition_strike, "RESISTANCE",
             "call OI addition", WEIGHT_SWING,
             f"largest call OI addition at {option_metrics.max_call_oi_addition_strike:.0f}")
    if option_metrics.max_put_oi_addition_strike is not None:
        _add(levels, option_metrics.max_put_oi_addition_strike, "SUPPORT",
             "put OI addition", WEIGHT_SWING,
             f"largest put OI addition at {option_metrics.max_put_oi_addition_strike:.0f}")

    # Round numbers, but only the nearby ones, and only when ATR gives a scale.
    if atr > 0:
        base = round(spot / ROUND_NUMBER_STEP) * ROUND_NUMBER_STEP
        for offset in (-ROUND_NUMBER_STEP, 0.0, ROUND_NUMBER_STEP):
            price = base + offset
            if abs(price - spot) <= atr * ROUND_NUMBER_MAX_ATR and abs(price - spot) > 1e-9:
                _add(levels, price, kind_for(price), "round number",
                     WEIGHT_ROUND_NUMBER, f"round level at {price:.0f}")

    tolerance = atr * 0.25 if atr > 0 else settings.instruments.strike_step * 0.2
    return LevelSet(levels=_merge(levels, tolerance))
