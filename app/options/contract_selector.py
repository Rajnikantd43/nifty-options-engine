"""Choose the option contract to alert on.

Candidates are ATM, one strike ITM and one strike OTM (expandable by config).
Each is scored on liquidity, spread, delta and theta. A contract is never chosen
because it is cheap: premium enters the score only as a mild tie-break, and a
deep-OTM lottery ticket loses on delta.

Every rejection is recorded with its reason, so the alert can state not just
what was picked but what was passed over and why.
"""

from dataclasses import dataclass
from typing import Sequence

from app.config.settings import Settings
from app.market_data.models import (
    ContractChoice, Direction, OptionChainSnapshot, OptionLeg, OptionStrike,
    OptionType,
)
from app.options.contracts import ContractRegistry, atm_strike
from app.utils.logging import get_logger

LOGGER = get_logger("selector")

# Delta bands. A long option wants enough delta to respond to the move, without
# paying so much premium that theta dominates.
_DELTA_IDEAL_LOW = 0.35
_DELTA_IDEAL_HIGH = 0.65
_DELTA_HARD_FLOOR = 0.20

_SCORE_LIQUIDITY = 3.0
_SCORE_SPREAD = 3.0
_SCORE_DELTA = 3.0
_SCORE_THETA = 1.0
_SCORE_PREMIUM = 0.5


@dataclass(frozen=True)
class _Candidate:
    strike: float
    leg: OptionLeg
    moneyness: str


def _moneyness(strike: float, atm: float, option_type: OptionType) -> str:
    if abs(strike - atm) < 1e-6:
        return "ATM"
    if option_type is OptionType.CE:
        return "ITM" if strike < atm else "OTM"
    return "ITM" if strike > atm else "OTM"


def _gather(chain: OptionChainSnapshot, atm: float, step: int,
            option_type: OptionType, each_side: int) -> list[_Candidate]:
    """ATM plus `each_side` strikes either way, where both exist in the chain."""
    result: list[_Candidate] = []
    for offset in range(-each_side, each_side + 1):
        strike = atm + offset * step
        row: OptionStrike | None = chain.strike_at(strike)
        if row is None:
            continue
        leg = row.leg(option_type)
        if leg is None:
            continue
        result.append(_Candidate(strike=strike, leg=leg,
                                 moneyness=_moneyness(strike, atm, option_type)))
    return result


def _score(candidate: _Candidate, settings: Settings,
           premium_range: tuple[float, float]) -> tuple[float, list[str]]:
    """Score one candidate. Higher is better. Returns the reasons too."""
    risk = settings.risk
    leg = candidate.leg
    reasons: list[str] = []
    score = 0.0

    # Liquidity: open interest and volume, each relative to the configured floor.
    if leg.open_interest is not None and risk.min_option_oi > 0:
        ratio = min(leg.open_interest / (risk.min_option_oi * 4.0), 1.0)
        score += _SCORE_LIQUIDITY * 0.6 * ratio
        reasons.append(f"open interest {leg.open_interest:,.0f}")
    if leg.volume is not None and risk.min_option_volume > 0:
        ratio = min(leg.volume / (risk.min_option_volume * 20.0), 1.0)
        score += _SCORE_LIQUIDITY * 0.4 * ratio
        reasons.append(f"volume {leg.volume:,}")

    # Spread: a tight book is worth more than anything else on an intraday exit.
    spread_percent = leg.spread_percent
    if spread_percent is not None:
        headroom = max(0.0, 1.0 - spread_percent / max(risk.max_acceptable_spread_percent, 0.01))
        score += _SCORE_SPREAD * headroom
        reasons.append(f"spread {spread_percent:.2f}%")

    # Delta: reward the ideal band, penalise the extremes.
    delta = abs(leg.delta) if leg.delta is not None else None
    if delta is not None:
        if _DELTA_IDEAL_LOW <= delta <= _DELTA_IDEAL_HIGH:
            score += _SCORE_DELTA
            reasons.append(f"delta {delta:.2f} is in the responsive band")
        else:
            distance = min(abs(delta - _DELTA_IDEAL_LOW), abs(delta - _DELTA_IDEAL_HIGH))
            score += max(0.0, _SCORE_DELTA * (1.0 - distance * 3.0))
            reasons.append(f"delta {delta:.2f} is outside the ideal band")

    # Theta relative to premium: how much of the position decays per day.
    if leg.theta is not None and leg.last_price:
        decay = abs(leg.theta) / leg.last_price
        score += _SCORE_THETA * max(0.0, 1.0 - decay * 10.0)
        reasons.append(f"theta {leg.theta:.1f} against premium {leg.last_price:.1f}")

    # Premium is a mild tie-break only, and a mid-range premium scores best so
    # that "cheapest" is never the deciding factor.
    low, high = premium_range
    if leg.last_price is not None and high > low:
        position = (leg.last_price - low) / (high - low)
        score += _SCORE_PREMIUM * (1.0 - abs(position - 0.5) * 2.0)

    return score, reasons


def select(
    direction: Direction,
    spot: float,
    chain: OptionChainSnapshot | None,
    settings: Settings,
    registry: ContractRegistry | None = None,
    each_side: int = 1,
) -> tuple[ContractChoice | None, list[str]]:
    """Pick the best contract for `direction`, or explain why none qualifies."""
    rejections: list[str] = []
    if chain is None or not chain.strikes:
        return None, ["option chain unavailable"]

    option_type = OptionType.CE if direction is Direction.CALL else OptionType.PE
    step = registry.strike_step if registry is not None else settings.instruments.strike_step
    atm = atm_strike(spot, step)
    if chain.strike_at(atm) is None:
        # Fall back to the nearest listed strike so a sparse chain still works.
        nearest = min(chain.strikes, key=lambda item: abs(item.strike - spot))
        atm = nearest.strike

    # Default is ATM plus one ITM and one OTM. A caller may widen this, but never
    # beyond the strike window the option chain is actually being fetched for.
    reach = max(1, min(each_side, settings.instruments.atm_strikes_each_side))
    candidates = _gather(chain, atm, step, option_type, reach)
    if not candidates:
        return None, [f"no {option_type} legs found around strike {atm:.0f}"]

    risk = settings.risk
    tradeable: list[_Candidate] = []
    for candidate in candidates:
        ok, problems = candidate.leg.is_tradeable(
            risk.min_option_oi, risk.min_option_volume,
            risk.max_acceptable_spread_percent)
        delta = abs(candidate.leg.delta) if candidate.leg.delta is not None else None
        if delta is not None and delta < _DELTA_HARD_FLOOR:
            ok = False
            problems = list(problems) + [
                f"delta {delta:.2f} below the floor {_DELTA_HARD_FLOOR:.2f}"]
        if ok:
            tradeable.append(candidate)
        else:
            rejections.append(
                f"{candidate.strike:.0f} {option_type} ({candidate.moneyness}): "
                + ", ".join(problems))

    if not tradeable:
        return None, rejections or ["no candidate passed the liquidity gate"]

    premiums = [item.leg.last_price for item in tradeable if item.leg.last_price]
    premium_range = (min(premiums), max(premiums)) if premiums else (0.0, 0.0)

    scored = []
    for candidate in tradeable:
        score, reasons = _score(candidate, settings, premium_range)
        scored.append((score, candidate, reasons))
    scored.sort(key=lambda item: item[0], reverse=True)

    best_score, best, best_reasons = scored[0]
    for score, candidate, _ in scored[1:]:
        rejections.append(
            f"{candidate.strike:.0f} {option_type} ({candidate.moneyness}): "
            f"scored {score:.2f} against {best_score:.2f}")

    leg = best.leg
    symbol = f"NIFTY {chain.expiry} {best.strike:.0f} {option_type}"
    if registry is not None:
        contract = registry.find(best.strike, option_type)
        if contract is not None:
            symbol = contract.trading_symbol

    assert leg.last_price is not None   # guaranteed by is_tradeable
    choice = ContractChoice(
        instrument_key=leg.instrument_key,
        trading_symbol=symbol,
        expiry=chain.expiry,
        strike=best.strike,
        option_type=option_type,
        last_price=leg.last_price,
        bid_price=leg.bid_price,
        ask_price=leg.ask_price,
        spread=leg.spread,
        spread_percent=leg.spread_percent,
        volume=leg.volume,
        open_interest=leg.open_interest,
        implied_volatility=leg.implied_volatility,
        delta=leg.delta,
        theta=leg.theta,
        gamma=leg.gamma,
        vega=leg.vega,
        moneyness=best.moneyness,
        score=round(best_score, 3),
        reasons=tuple(best_reasons),
        rejected=tuple(rejections),
    )
    LOGGER.info("Selected %s %.0f %s (score %.2f)",
                option_type, best.strike, best.moneyness, best_score)
    return choice, rejections


def refresh_price(choice: ContractChoice,
                  chain: OptionChainSnapshot | None) -> ContractChoice:
    """Re-read the selected contract's live figures from a newer chain."""
    if chain is None:
        return choice
    row = chain.strike_at(choice.strike)
    leg = row.leg(choice.option_type) if row is not None else None
    if leg is None or leg.last_price is None:
        return choice
    from dataclasses import replace
    return replace(
        choice, last_price=leg.last_price, bid_price=leg.bid_price,
        ask_price=leg.ask_price, spread=leg.spread,
        spread_percent=leg.spread_percent, volume=leg.volume,
        open_interest=leg.open_interest, implied_volatility=leg.implied_volatility,
        delta=leg.delta, theta=leg.theta, gamma=leg.gamma, vega=leg.vega,
    )
