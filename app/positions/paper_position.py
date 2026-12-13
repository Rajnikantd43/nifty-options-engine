"""Paper position lifecycle.

Simulation only. There is no order-placement code anywhere in this project, so
"paper" is a structural property rather than a configuration flag.

Fill assumptions are stated rather than hidden, because a backtest that assumes
mid-price fills flatters itself:

* An entry fills at the **ask** when a quote exists, otherwise at the LTP.
* An exit fills at the **bid** when a quote exists, otherwise at the LTP.

That pays the spread in both directions, which is the pessimistic and realistic
choice for a retail options taker.
"""

from dataclasses import replace
from datetime import datetime

from app.config.settings import Settings
from app.positions import charges
from app.market_data.models import (
    Confidence, ContractChoice, Direction, EntryPlan, ExitReason, PaperPosition,
)
from app.utils.logging import get_logger
from app.utils.time_utils import require_aware

LOGGER = get_logger("paper")


def entry_fill_price(contract: ContractChoice) -> float:
    """Assume we pay the ask. Never better than the market."""
    if contract.ask_price is not None and contract.ask_price > 0:
        return contract.ask_price
    return contract.last_price


def exit_fill_price(contract: ContractChoice, fallback: float | None = None) -> float | None:
    """Assume we receive the bid."""
    if contract.bid_price is not None and contract.bid_price > 0:
        return contract.bid_price
    if contract.last_price:
        return contract.last_price
    return fallback


def open_position(
    position_id: str,
    direction: Direction,
    opened_at: datetime,
    entry_spot: float,
    contract: ContractChoice,
    plan: EntryPlan,
    quantity: int,
    lots: int,
    stop_premium: float | None,
    thesis: tuple[str, ...],
    evidence: tuple[str, ...],
    confidence: Confidence,
    settings: Settings | None = None,
) -> PaperPosition:
    """Create the position record that the exit engine will monitor.

    With `settings`, the buy order's charges are booked immediately.
    """
    premium = entry_fill_price(contract)
    position = PaperPosition(
        position_id=position_id,
        direction=direction,
        opened_at=require_aware(opened_at),
        entry_spot=entry_spot,
        contract=contract,
        entry_premium=premium,
        quantity=quantity,
        lots=lots,
        plan=plan,
        thesis=thesis,
        evidence=evidence,
        confidence=confidence,
        stop_premium=stop_premium,
        remaining_quantity=quantity,
    )
    if settings is not None:
        position.charges = charges.order_charges(premium, quantity, charges.BUY, settings)
    LOGGER.info("Paper position opened: %s %s %.0f%s at premium %.2f (%d units)",
                position_id, direction, contract.strike, contract.option_type,
                premium, quantity)
    return position


def update_excursion(position: PaperPosition, spot: float,
                     premium: float | None) -> None:
    """Track the best and worst levels seen, for trailing stops and reporting."""
    if position.highest_spot is None or spot > position.highest_spot:
        position.highest_spot = spot
    if position.lowest_spot is None or spot < position.lowest_spot:
        position.lowest_spot = spot
    if premium is not None:
        if position.highest_premium is None or premium > position.highest_premium:
            position.highest_premium = premium


def update_trailing_stop(position: PaperPosition, spot: float,
                         atr: float | None, settings: Settings) -> bool:
    """Ratchet the underlying trailing stop. Returns True when it moved.

    The trail only ever tightens, and only once the position has moved in our
    favour by TRAIL_ACTIVATE_ATR_MULTIPLE. A trailing stop that could loosen
    would not be a stop.
    """
    if atr is None or atr <= 0:
        return False
    risk = settings.risk
    activate = atr * risk.trail_activate_atr_multiple
    distance = atr * risk.stop_atr_multiple

    if position.direction is Direction.CALL:
        if spot - position.entry_spot < activate:
            return False
        candidate = spot - distance
        if position.trailing_stop is None or candidate > position.trailing_stop:
            position.trailing_stop = round(candidate, 2)
            return True
        return False

    if position.entry_spot - spot < activate:
        return False
    candidate = spot + distance
    if position.trailing_stop is None or candidate < position.trailing_stop:
        position.trailing_stop = round(candidate, 2)
        return True
    return False


def effective_stop(position: PaperPosition) -> float:
    """The tighter of the original and trailing stops."""
    original = position.plan.stop
    trailing = position.trailing_stop
    if trailing is None:
        return original
    if position.direction is Direction.CALL:
        return max(original, trailing)
    return min(original, trailing)


def apply_partial_exit(position: PaperPosition, premium: float,
                       fraction: float, at: datetime,
                       settings: Settings | None = None) -> float:
    """Close part of the position, banking the realised amount.

    Returns the gross realised P&L for the slice; with `settings`, the sell
    order's charges are added to the position. Lot integrity is preserved: a
    partial exit always leaves a whole number of lots on both sides, because a
    fractional lot cannot exist.
    """
    lot_size = max(position.quantity // max(position.lots, 1), 1)
    lots_remaining = position.remaining_quantity // lot_size
    lots_to_close = int(lots_remaining * fraction)
    # With a single lot there is nothing to halve, so a partial becomes a full
    # exit rather than a no-op that silently ignores the instruction.
    lots_to_close = max(lots_to_close, 1)
    lots_to_close = min(lots_to_close, lots_remaining)

    units = lots_to_close * lot_size
    realised = (premium - position.entry_premium) * units
    position.partial_pnl += realised
    position.remaining_quantity -= units
    position.partial_exit_done = True
    if settings is not None:
        position.charges += charges.order_charges(premium, units, charges.SELL, settings)

    if position.remaining_quantity <= 0:
        close_position(position, premium, position.entry_spot, ExitReason.TARGET, at)
    LOGGER.info("Partial exit: %d units at %.2f, realised %.0f", units, premium, realised)
    return realised


def close_position(position: PaperPosition, premium: float | None, spot: float,
                   reason: ExitReason, at: datetime,
                   settings: Settings | None = None) -> float:
    """Close the remainder and finalise realised P&L, net of charges."""
    if not position.is_open:
        return position.total_pnl

    units = max(position.remaining_quantity, 0)
    if premium is not None and units > 0:
        position.realised_pnl = (premium - position.entry_premium) * units
        if settings is not None:
            position.charges += charges.order_charges(premium, units, charges.SELL, settings)
    else:
        position.realised_pnl = 0.0

    position.exit_premium = premium
    position.exit_spot = spot
    position.exit_reason = reason
    position.closed_at = require_aware(at)
    position.remaining_quantity = 0
    position.is_open = False
    LOGGER.info("Paper position closed: %s reason=%s total P&L %.0f",
                position.position_id, reason, position.total_pnl)
    return position.total_pnl


def refresh_contract(position: PaperPosition, contract: ContractChoice) -> None:
    """Update the stored contract with fresh quotes, keeping identity intact."""
    if contract.instrument_key != position.contract.instrument_key:
        return
    position.contract = replace(position.contract,
                                last_price=contract.last_price,
                                bid_price=contract.bid_price,
                                ask_price=contract.ask_price,
                                spread=contract.spread,
                                spread_percent=contract.spread_percent,
                                volume=contract.volume,
                                open_interest=contract.open_interest,
                                implied_volatility=contract.implied_volatility,
                                delta=contract.delta, theta=contract.theta,
                                gamma=contract.gamma, vega=contract.vega)


def new_position_id(at: datetime, direction: Direction, strike: float) -> str:
    return f"{require_aware(at):%Y%m%d-%H%M}-{direction}-{strike:.0f}"
