"""The risk engine. Its verdict is final.

`RiskEngine.evaluate()` is the last gate before an alert. It is called *after*
the AI layer, and nothing downstream may re-approve what it blocked. The AI
cannot reach this module: `apply()` in the AI layer returns a candidate, and
this engine then judges that candidate independently.

Every rejection names its exact reason, because "SIGNAL_BLOCKED" without a cause
is unusable in a post-mortem.

Position sizing note: risk is expressed in *option premium*, since that is what
a long option position can actually lose. The stop is a premium level derived
from the underlying stop distance via delta, and the number of lots is capped so
that hitting the stop costs no more than MAX_RISK_PER_TRADE_PERCENT of capital.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Sequence

from app.config.settings import Settings
from app.market_data.models import (
    Candidate, ContractChoice, Direction, EntryPlan, Level, LevelSet, OptionType,
    RiskDecision, StructureSnapshot, TechnicalSnapshot,
)
from app.positions import charges
from app.utils.logging import get_logger
from app.utils.time_utils import combine, require_aware, trading_date

LOGGER = get_logger("risk")


@dataclass
class DayState:
    """Per-session counters the risk engine consults. Rebuilt on restart."""

    day: date
    trades_taken: int = 0
    consecutive_losses: int = 0
    realised_pnl: float = 0.0
    last_loss_at: datetime | None = None
    alerts_sent: int = 0
    blocked_count: int = 0
    valuation_incomplete: bool = False
    reasons_seen: list[str] = field(default_factory=list)

    def record_trade(self, pnl: float, closed_at: datetime, streak: bool = True) -> None:
        """streak=False (rc-.47): a paper trade whose real entry was never placed while
        trading live. It stays in the paper ledger but neither extends nor resets the
        consecutive-loss streak and starts no loss cooldown: no real money was lost."""
        self.trades_taken += 1
        self.realised_pnl += pnl
        if not streak:
            return
        if pnl < 0:
            self.consecutive_losses += 1
            self.last_loss_at = require_aware(closed_at)
        else:
            self.consecutive_losses = 0


# The structural invalidation may sit at most this many ATR from spot. Beyond
# that the thesis is too loose for a risk-capped stop to relate to it at all.
_MAX_INVALIDATION_ATR = 3.0
# A stop closer than this is inside the noise and would be hit at random.
_MIN_STOP_ATR = 0.4
# Only a level with at least this much weight may cap a target. A bare round
# number (weight 1.0) is weak evidence and should not override an ATR-derived
# target; a previous-day extreme or an OI wall (weight 3.0) should.
# See indicators/levels.py for the weight scale.
_TARGET_CAP_MIN_WEIGHT = 2.0


def _first_significant(candidates: Sequence[Level]) -> Level | None:
    """Nearest level heavy enough to cap a target."""
    for level in candidates:
        if level.weight >= _TARGET_CAP_MIN_WEIGHT:
            return level
    return None


def build_entry_plan(
    direction: Direction,
    spot: float,
    technical: TechnicalSnapshot,
    structure: StructureSnapshot,
    levels: LevelSet,
    settings: Settings,
) -> tuple[EntryPlan | None, list[str]]:
    """Derive entry zone, invalidation, stop and targets from real structure.

    Invalidation and stop are deliberately different things:

    * **Invalidation** is structural — the swing level or support/resistance
      whose breach means the thesis was wrong. It is never an ATR offset.
    * **Stop** is where the paper position is cut, and it is the *tighter* of
      the structural level and an ATR-based cap. When the structural level is
      far away (price at a swing high, for instance) the ATR cap applies, and
      the plan records that risk was capped short of the invalidation.

    Being stopped before the thesis is formally invalidated is an accepted
    trade-off: it bounds loss per trade, and the exit engine still exits
    separately on STRUCTURE_INVALIDATED if the level does break.

    Returns `(None, reasons)` when no defensible invalidation exists — a valid
    NO_TRADE outcome rather than something papered over with an invented number.
    """
    risk = settings.risk
    atr = technical.atr
    reasons: list[str] = []

    if atr is None or atr <= 0:
        return None, ["ATR unavailable, so no stop distance can be derived"]

    bullish = direction is Direction.CALL

    # Gather every structural level on the protective side, then take the
    # closest one that is far enough away to mean something. A level one point
    # from spot cannot invalidate a thesis: it is inside the bar's own noise, and
    # a stop there would be hit at random. A level several ATR away cannot
    # anchor a risk-capped stop either. The usable band is between the two.
    candidates: list[tuple[float, float, str]] = []
    if bullish:
        anchor = structure.last_swing_low
        if anchor is not None and anchor < spot:
            candidates.append((spot - anchor, anchor, "the last swing low"))
        for level in levels.supports_below(spot):
            candidates.append((spot - level.price, level.price, level.source))
    else:
        anchor = structure.last_swing_high
        if anchor is not None and anchor > spot:
            candidates.append((anchor - spot, anchor, "the last swing high"))
        for level in levels.resistances_above(spot):
            candidates.append((level.price - spot, level.price, level.source))

    if not candidates:
        side = "below" if bullish else "above"
        return None, [f"no swing level or support/resistance {side} spot to "
                      f"invalidate against"]

    minimum = atr * _MIN_STOP_ATR
    maximum = atr * _MAX_INVALIDATION_ATR
    usable = sorted((item for item in candidates if minimum <= item[0] <= maximum),
                    key=lambda item: item[0])
    if not usable:
        closest = min(candidates, key=lambda item: item[0])
        if closest[0] < minimum:
            return None, [
                f"the nearest invalidation ({closest[2]} at {closest[1]:.0f}) is only "
                f"{closest[0] / atr:.2f} ATR away, inside the noise"]
        return None, [
            f"the nearest invalidation ({closest[2]} at {closest[1]:.0f}) is "
            f"{closest[0] / atr:.2f} ATR away, too far to anchor a risk-capped stop"]

    invalidation_distance, invalidation, source = usable[0]
    reasons.append(f"invalidation is {source} at {invalidation:.0f}")

    buffer = atr * 0.15
    structural_stop = invalidation - buffer if bullish else invalidation + buffer
    atr_stop = (spot - atr * risk.stop_atr_multiple if bullish
                else spot + atr * risk.stop_atr_multiple)

    # Take whichever stop is closer to spot: risk is capped, never widened.
    if bullish:
        stop = max(structural_stop, atr_stop)
    else:
        stop = min(structural_stop, atr_stop)

    if abs(stop - atr_stop) < 1e-9 and abs(structural_stop - atr_stop) > 1e-9:
        reasons.append(
            f"risk capped at {risk.stop_atr_multiple:.2f} ATR; the structural "
            f"invalidation at {invalidation:.0f} is further away")

    if bullish:
        target1 = spot + atr * risk.target1_atr_multiple
        target2 = spot + atr * risk.target2_atr_multiple
        obstacle = _first_significant(levels.resistances_above(spot))
        if obstacle is not None and obstacle.price < target1:
            # Never claim a target beyond an obstacle we have already identified.
            target1 = obstacle.price
            reasons.append(f"target 1 capped at {obstacle.source} {obstacle.price:.0f}")
        entry_low, entry_high = spot - atr * 0.1, spot + atr * 0.2
    else:
        target1 = spot - atr * risk.target1_atr_multiple
        target2 = spot - atr * risk.target2_atr_multiple
        obstacle = _first_significant(levels.supports_below(spot))
        if obstacle is not None and obstacle.price > target1:
            target1 = obstacle.price
            reasons.append(f"target 1 capped at {obstacle.source} {obstacle.price:.0f}")
        entry_low, entry_high = spot - atr * 0.2, spot + atr * 0.1

    # Risk and reward are both measured from the entry reference — the midpoint
    # of the entry zone — not from the last close. That is the price the paper
    # fill is assumed to occur near, and it is the same figure
    # `EntryPlan.risk_points` reports, so the ratio in the alert always matches
    # the distances printed beside it.
    entry_reference = (entry_low + entry_high) / 2.0
    risk_points = abs(entry_reference - stop)
    if risk_points < atr * _MIN_STOP_ATR:
        return None, [
            f"stop is only {risk_points / atr:.2f} ATR from the entry reference, "
            f"inside the noise"]
    reward_points = abs(target1 - entry_reference)
    reward_risk = reward_points / risk_points
    reasons.append(f"stop {risk_points:.0f} points, target 1 {reward_points:.0f} points")

    return EntryPlan(
        direction=direction,
        entry_zone_low=round(entry_low, 2), entry_zone_high=round(entry_high, 2),
        invalidation=round(invalidation, 2), stop=round(stop, 2),
        target1=round(target1, 2), target2=round(target2, 2),
        reward_risk=round(reward_risk, 2), basis=tuple(reasons),
    ), reasons


class RiskEngine:
    """Absolute authority over whether an alert may be sent."""

    def __init__(self, settings: Settings, state: DayState | None = None) -> None:
        self.settings = settings
        self.state = state if state is not None else DayState(day=trading_date())
        # Set from the broker's own contract data once discovery has run. The
        # exchange has changed NIFTY's lot size before, so a configured value is
        # only a fallback; sizing against a stale lot size would misstate risk.
        self.lot_size_override: int | None = None

    def lot_size(self) -> int:
        if self.lot_size_override and self.lot_size_override > 0:
            return self.lot_size_override
        return max(self.settings.risk.lot_size, 1)

    # -------------------------------------------------------------- sub-checks

    def _session_checks(self, now: datetime) -> list[str]:
        risk = self.settings.risk
        day = require_aware(now).date()
        clock = require_aware(now).timetz().replace(tzinfo=None)
        reasons: list[str] = []

        if clock < risk.new_entry_start_time:
            reasons.append(
                f"before the entry window opens at {risk.new_entry_start_time:%H:%M}")
        if clock >= risk.new_entry_cutoff_time:
            reasons.append(
                f"past the new-entry cutoff of {risk.new_entry_cutoff_time:%H:%M}")
        if clock >= risk.mandatory_exit_time:
            reasons.append(
                f"past the mandatory exit time of {risk.mandatory_exit_time:%H:%M}")
        if combine(day, risk.market_close_time) <= require_aware(now):
            reasons.append("market is closed")
        return reasons

    def _limit_checks(self, now: datetime) -> list[str]:
        risk = self.settings.risk
        state = self.state
        reasons: list[str] = []

        if state.valuation_incomplete:
            reasons.append("a closed paper position has no exit valuation; further entries blocked")
        if state.trades_taken >= risk.max_trades_per_day:
            reasons.append(
                f"daily trade limit reached ({state.trades_taken}/{risk.max_trades_per_day})")
        if state.consecutive_losses >= risk.max_consecutive_losses:
            reasons.append(
                f"{state.consecutive_losses} consecutive losses reached the limit "
                f"of {risk.max_consecutive_losses}")
        if state.realised_pnl <= -risk.max_daily_loss:
            reasons.append(
                f"daily loss limit reached (realised {state.realised_pnl:,.0f} "
                f"against a limit of {risk.max_daily_loss:,.0f})")
        if state.last_loss_at is not None and risk.cooldown_after_loss_minutes > 0:
            resume_at = state.last_loss_at + timedelta(minutes=risk.cooldown_after_loss_minutes)
            if require_aware(now) < resume_at:
                reasons.append(f"in cooldown after a loss until {resume_at:%H:%M}")
        return reasons

    def _contract_checks(self, contract: ContractChoice) -> list[str]:
        risk = self.settings.risk
        reasons: list[str] = []

        if contract.last_price is None or contract.last_price <= 0:
            reasons.append("selected contract has no last traded price")
        if contract.spread_percent is None:
            reasons.append("selected contract has no usable bid/ask")
        elif contract.spread_percent > risk.max_acceptable_spread_percent:
            reasons.append(
                f"spread {contract.spread_percent:.2f}% exceeds the maximum "
                f"{risk.max_acceptable_spread_percent:.2f}%")
        if contract.open_interest is None:
            reasons.append("selected contract has no open interest data")
        elif contract.open_interest < risk.min_option_oi:
            reasons.append(
                f"open interest {contract.open_interest:,.0f} below the minimum "
                f"{risk.min_option_oi:,}")
        if contract.volume is None:
            reasons.append("selected contract has no volume data")
        elif contract.volume < risk.min_option_volume:
            reasons.append(
                f"volume {contract.volume:,} below the minimum {risk.min_option_volume:,}")
        return reasons

    def _plan_checks(self, plan: EntryPlan) -> list[str]:
        risk = self.settings.risk
        reasons: list[str] = []
        if plan.reward_risk < risk.min_reward_risk:
            reasons.append(
                f"reward/risk {plan.reward_risk:.2f} below the minimum "
                f"{risk.min_reward_risk:.2f}")
        if plan.risk_points <= 0:
            reasons.append("entry plan has no risk distance")
        return reasons

    # ------------------------------------------------------------------ sizing

    def size_position(self, contract: ContractChoice,
                      plan: EntryPlan) -> tuple[int, int, float, float]:
        """Return (quantity, lots, risk_amount, stop_premium).

        The premium stop is derived from the underlying stop distance through
        delta. Without a delta, a conservative fixed fraction of the premium is
        used instead, and that assumption is surfaced in the alert.
        """
        risk = self.settings.risk
        lot_size = self.lot_size()
        premium = contract.ask_price if contract.ask_price and contract.ask_price > 0 else contract.last_price

        delta = abs(contract.delta) if contract.delta else None
        if delta and delta > 0.05:
            premium_loss_per_unit = min(plan.risk_points * delta, premium * 0.9)
        else:
            # No usable delta: assume the option loses 35% of its premium at the
            # underlying stop. Deliberately pessimistic.
            premium_loss_per_unit = premium * 0.35

        premium_loss_per_unit = max(premium_loss_per_unit, premium * 0.05)
        stop_premium = max(premium - premium_loss_per_unit, 0.05)

        budget = risk.max_loss_per_trade
        # A stopped trade also pays charges on the way in and out, so they come
        # out of the same budget. Charges are per order, so the estimate per lot
        # is pessimistic for multi-lot positions; that errs on the safe side.
        charges_per_lot = charges.round_trip_charges(premium, stop_premium, lot_size,
                                                     self.settings)
        risk_per_lot = premium_loss_per_unit * lot_size + charges_per_lot
        lots = 0 if risk_per_lot <= 0 else int(budget // risk_per_lot)
        # Paying the ask must fit cash capital as well as the loss budget.
        if premium > 0:
            cash_available = max(0.0, risk.paper_capital + self.state.realised_pnl)
            lots = min(lots, int(cash_available // (premium * lot_size)))
            while lots > 0 and (premium * lots * lot_size
                    + charges.order_charges(premium, lots * lot_size, charges.BUY, self.settings)
                    > cash_available):
                lots -= 1
        lots = max(lots, 0)
        quantity = lots * lot_size
        risk_amount = (premium_loss_per_unit * quantity
                       + charges.round_trip_charges(premium, stop_premium, quantity,
                                                    self.settings))
        return quantity, lots, risk_amount if lots else 0.0, round(stop_premium, 2)

    # ------------------------------------------------------------------ verdict

    def evaluate(self, now: datetime, candidate: Candidate,
                 contract: ContractChoice | None,
                 plan: EntryPlan | None,
                 market_blocks: Sequence[str] = ()) -> RiskDecision:
        """Final approval for one prospective entry. A block here is absolute.

        `market_blocks` carries option-level checks the caller ran against
        market history this engine does not hold (premium confirmation, IV
        rank). They are adopted as risk reasons, so they block exactly like any
        other limit and appear in the same audit trail.
        """
        if candidate is Candidate.NO_TRADE:
            return RiskDecision(approved=False, reasons=("no candidate to size",))

        reasons: list[str] = list(market_blocks)
        reasons.extend(self._session_checks(now))
        reasons.extend(self._limit_checks(now))

        if contract is None:
            reasons.append("no suitable option contract was selected")
        if plan is None:
            reasons.append("no defensible entry plan could be derived")

        if contract is not None:
            reasons.extend(self._contract_checks(contract))
        if plan is not None:
            reasons.extend(self._plan_checks(plan))

        # Direction consistency: a CALL candidate must be paired with a CE.
        if contract is not None:
            expected = OptionType.CE if candidate is Candidate.CALL_CANDIDATE else OptionType.PE
            if contract.option_type is not expected:
                reasons.append(
                    f"contract type {contract.option_type} does not match the "
                    f"{candidate} direction")

        if reasons:
            self.state.blocked_count += 1
            self.state.reasons_seen.extend(reasons)
            LOGGER.info("SIGNAL_BLOCKED: %s", "; ".join(reasons))
            return RiskDecision(approved=False, reasons=tuple(reasons))

        assert contract is not None and plan is not None
        quantity, lots, risk_amount, _ = self.size_position(contract, plan)
        if lots < 1:
            reason = (f"one lot of {self.lot_size()} risks more than the "
                      f"per-trade budget of {self.settings.risk.max_loss_per_trade:,.0f}")
            self.state.blocked_count += 1
            self.state.reasons_seen.append(reason)
            LOGGER.info("SIGNAL_BLOCKED: %s", reason)
            return RiskDecision(approved=False, reasons=(reason,))

        return RiskDecision(
            approved=True,
            reasons=(f"{lots} lot(s), {quantity} units, "
                     f"risking about {risk_amount:,.0f} of "
                     f"{self.settings.risk.max_loss_per_trade:,.0f}",),
            quantity=quantity, lots=lots, risk_amount=risk_amount,
            reward_risk=plan.reward_risk,
        )

    def must_exit_now(self, now: datetime) -> bool:
        """True at or after the mandatory exit time. Nothing may override this."""
        clock = require_aware(now).timetz().replace(tzinfo=None)
        return clock >= self.settings.risk.mandatory_exit_time

    def roll_day(self, day: date) -> None:
        if day != self.state.day:
            LOGGER.info("Resetting risk counters for %s", day.isoformat())
            self.state = DayState(day=day)
