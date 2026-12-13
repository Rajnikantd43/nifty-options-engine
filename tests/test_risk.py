"""Risk engine authority, entry plans and contract selection."""

from datetime import date, timedelta

import pytest

from app.config.settings import InstrumentConfig, RiskConfig, Settings
from app.market_data.models import (
    Candidate, ContractChoice, Direction, Level, LevelSet, OptionType,
    StructureSnapshot, TechnicalSnapshot,
)
from app.options import contract_selector
from app.options.option_chain import parse_chain
from app.risk.risk_engine import DayState, RiskEngine, build_entry_plan

from tests.conftest import ist
from tests.test_options import chain_row


SPOT = 24_900.0
UNDERLYING = "NSE_INDEX|Nifty 50"


def technical(atr=40.0) -> TechnicalSnapshot:
    return TechnicalSnapshot(atr=atr, ready=True, day_high=24_950.0, day_low=24_800.0)


def structure(high=24_930.0, low=24_875.0) -> StructureSnapshot:
    """A viable setup: the swing levels sit inside the 1.2 ATR stop limit.

    With ATR 40 the stop may be at most 48 points from spot, so a swing low
    60+ points away legitimately yields no plan.
    """
    return StructureSnapshot(last_swing_high=high, last_swing_low=low,
                             range_high=25_000.0, range_low=24_750.0)


def levels(support=24_820.0, resistance=25_050.0) -> LevelSet:
    return LevelSet(levels=(
        Level(support, "SUPPORT", "previous day low", 3.0, "prior session low"),
        Level(resistance, "RESISTANCE", "previous day high", 3.0, "prior session high"),
    ))


def good_contract(**overrides) -> ContractChoice:
    base = dict(
        instrument_key="NSE_FO|CE24900", trading_symbol="NIFTY 24900 CE",
        expiry="2026-10-01", strike=24_900.0, option_type=OptionType.CE,
        last_price=120.0, bid_price=119.8, ask_price=120.2, spread=0.4,
        spread_percent=0.33, volume=500_000, open_interest=1_500_000.0,
        implied_volatility=13.5, delta=0.52, theta=-8.0,
    )
    base.update(overrides)
    return ContractChoice(**base)


def engine(**risk_overrides) -> RiskEngine:
    settings = Settings(risk=RiskConfig(**risk_overrides)) if risk_overrides else Settings()
    return RiskEngine(settings, DayState(day=date(2026, 9, 28)))


# ------------------------------------------------------------------ entry plan

def test_a_call_plan_uses_structure_for_its_invalidation():
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                                     levels(), Settings())
    assert plan is not None
    assert plan.invalidation == pytest.approx(24_875.0)      # the swing low
    assert plan.stop < plan.invalidation
    assert plan.target1 > SPOT and plan.target2 > plan.target1
    assert plan.reward_risk > 0
    assert any("swing low" in reason for reason in reasons)


def test_a_put_plan_mirrors_the_call_plan():
    plan, _ = build_entry_plan(Direction.PUT, SPOT, technical(), structure(),
                               levels(), Settings())
    assert plan is not None
    assert plan.invalidation == pytest.approx(24_930.0)      # the swing high
    assert plan.stop > plan.invalidation
    assert plan.target1 < SPOT and plan.target2 < plan.target1


def test_no_plan_without_an_invalidation_level():
    """Stated requirement: no sensible invalidation means NO_TRADE."""
    bare = StructureSnapshot(range_high=25_000.0, range_low=24_750.0)
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), bare,
                                     LevelSet(), Settings())
    assert plan is None
    assert any("invalidate against" in reason for reason in reasons)


def test_no_plan_without_atr():
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, TechnicalSnapshot(ready=True),
                                     structure(), levels(), Settings())
    assert plan is None
    assert any("ATR unavailable" in reason for reason in reasons)


@pytest.mark.parametrize("swing_low", [24_500.0, 24_000.0])
def test_an_invalidation_too_far_away_is_refused(swing_low):
    """Beyond 3 ATR the thesis is too loose to anchor a risk-capped stop."""
    far = StructureSnapshot(last_swing_low=swing_low, range_high=25_000.0,
                            range_low=23_900.0)
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), far,
                                     LevelSet(), Settings())
    assert plan is None
    assert any("too far" in reason for reason in reasons)


def test_an_invalidation_inside_the_noise_is_refused():
    """A level one point from spot cannot invalidate anything."""
    touching = StructureSnapshot(last_swing_low=SPOT - 1.0, range_high=25_000.0,
                                 range_low=24_750.0)
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), touching,
                                     LevelSet(), Settings())
    assert plan is None
    assert any("inside the noise" in reason for reason in reasons)


def test_a_moderately_distant_invalidation_gets_an_atr_capped_stop():
    """The stop is capped at STOP_ATR_MULTIPLE rather than the trade refused."""
    settings = Settings()
    moderate = StructureSnapshot(last_swing_low=24_840.0, range_high=25_000.0,
                                 range_low=24_750.0)
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), moderate,
                                     levels(), settings)
    assert plan is not None
    # ATR 40, cap 1.2 ATR = 48 points below spot; the swing low is 60 away.
    assert plan.invalidation == pytest.approx(24_840.0)
    assert plan.stop == pytest.approx(SPOT - 48.0)
    # Risk is measured from the entry reference (zone midpoint), which sits
    # 0.05 ATR above spot, so the distance is 50 points rather than 48.
    assert plan.entry_reference == pytest.approx(SPOT + 2.0)
    assert plan.risk_points == pytest.approx(50.0)
    assert any("risk capped" in reason for reason in plan.basis)
    assert plan.reward_risk >= settings.risk.min_reward_risk


def test_a_minor_level_does_not_cap_a_target():
    """A bare round number is too weak to override an ATR-derived target."""
    from app.market_data.models import Level

    weak = LevelSet(levels=(
        Level(24_800.0, "SUPPORT", "previous day low", 3.0, "prior low"),
        Level(24_910.0, "RESISTANCE", "round number", 1.0, "round level"),
        Level(25_100.0, "RESISTANCE", "previous day high", 3.0, "prior high"),
    ))
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               weak, Settings())
    assert plan is not None
    assert plan.target1 > 24_910.0          # the round number did not cap it


def test_a_significant_level_does_cap_a_target():
    from app.market_data.models import Level

    strong = LevelSet(levels=(
        Level(24_800.0, "SUPPORT", "previous day low", 3.0, "prior low"),
        Level(24_930.0, "RESISTANCE", "call OI concentration", 3.0, "heavy call OI"),
    ))
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                                     strong, Settings())
    assert plan is not None
    assert plan.target1 == pytest.approx(24_930.0)
    assert any("capped at" in reason for reason in reasons)


def test_a_viable_plan_always_clears_the_minimum_reward_risk():
    """The stop cap and MIN_REWARD_RISK must be arithmetically consistent."""
    settings = Settings()
    for swing_low in (24_860.0, 24_875.0, 24_890.0):
        plan, _ = build_entry_plan(
            Direction.CALL, SPOT, technical(),
            StructureSnapshot(last_swing_low=swing_low, range_high=25_000.0,
                              range_low=24_750.0),
            levels(), settings)
        if plan is not None:
            assert plan.reward_risk >= settings.risk.min_reward_risk


def test_target_one_is_capped_at_a_known_obstacle():
    """A target is never claimed beyond a level we have already identified."""
    close_resistance = levels(resistance=24_930.0)
    plan, reasons = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                                     close_resistance, Settings())
    assert plan is not None
    assert plan.target1 == pytest.approx(24_930.0)
    assert any("capped at" in reason for reason in reasons)


def test_the_plan_records_the_basis_for_every_number():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    assert plan is not None and plan.basis
    assert plan.entry_reference > 0 and plan.risk_points > 0


# ------------------------------------------------------------ session windows

def test_entry_is_blocked_before_the_window_opens():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(ist(9, 20), Candidate.CALL_CANDIDATE,
                                 good_contract(), plan)
    assert decision.approved is False
    assert any("entry window opens" in reason for reason in decision.reasons)


def test_entry_is_blocked_after_the_cutoff():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(ist(14, 50), Candidate.CALL_CANDIDATE,
                                 good_contract(), plan)
    assert decision.approved is False
    assert any("cutoff" in reason for reason in decision.reasons)


def test_entry_is_allowed_inside_the_window():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(ist(11, 35), Candidate.CALL_CANDIDATE,
                                 good_contract(), plan)
    assert decision.approved is True, decision.reasons
    assert decision.lots >= 1 and decision.quantity >= 1
    assert "PASS" in decision.summary


def test_the_mandatory_exit_time_is_absolute():
    risk_engine = engine()
    assert risk_engine.must_exit_now(ist(15, 9)) is False
    assert risk_engine.must_exit_now(ist(15, 10)) is True
    assert risk_engine.must_exit_now(ist(15, 25)) is True


# --------------------------------------------------------------- daily limits

def approved_at(now, state=None, **risk_overrides):
    settings = Settings(risk=RiskConfig(**risk_overrides)) if risk_overrides else Settings()
    risk_engine = RiskEngine(settings, state or DayState(day=date(2026, 9, 28)))
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), settings)
    return risk_engine.evaluate(now, Candidate.CALL_CANDIDATE, good_contract(), plan)


def test_the_daily_trade_limit_blocks_further_entries():
    state = DayState(day=date(2026, 9, 28), trades_taken=4)
    decision = approved_at(ist(11, 35), state)
    assert decision.approved is False
    assert any("daily trade limit" in reason for reason in decision.reasons)


def test_consecutive_losses_block_further_entries():
    state = DayState(day=date(2026, 9, 28), consecutive_losses=2)
    decision = approved_at(ist(11, 35), state)
    assert decision.approved is False
    assert any("consecutive losses" in reason for reason in decision.reasons)


def test_the_daily_loss_limit_blocks_further_entries():
    # Default capital 500,000 at 3% => a 15,000 daily loss limit.
    state = DayState(day=date(2026, 9, 28), realised_pnl=-16_000.0)
    decision = approved_at(ist(11, 35), state)
    assert decision.approved is False
    assert any("daily loss limit" in reason for reason in decision.reasons)


def test_the_cooldown_after_a_loss_blocks_entries():
    state = DayState(day=date(2026, 9, 28), last_loss_at=ist(11, 30))
    decision = approved_at(ist(11, 35), state)
    assert decision.approved is False
    assert any("cooldown" in reason for reason in decision.reasons)


def test_entries_resume_after_the_cooldown_expires():
    state = DayState(day=date(2026, 9, 28), last_loss_at=ist(11, 0))
    assert approved_at(ist(11, 35), state).approved is True


def test_counters_reset_on_a_new_day():
    risk_engine = engine()
    risk_engine.state.trades_taken = 4
    risk_engine.roll_day(date(2026, 9, 29))
    assert risk_engine.state.trades_taken == 0
    assert risk_engine.state.day == date(2026, 9, 29)


def test_recording_a_loss_updates_the_streak():
    state = DayState(day=date(2026, 9, 28))
    state.record_trade(-1_000.0, ist(11, 0))
    state.record_trade(-500.0, ist(11, 30))
    assert state.consecutive_losses == 2
    assert state.realised_pnl == pytest.approx(-1_500.0)
    state.record_trade(2_000.0, ist(12, 0))
    assert state.consecutive_losses == 0


# ------------------------------------------------------------ contract quality

def test_a_wide_spread_blocks_the_alert():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(ist(11, 35), Candidate.CALL_CANDIDATE,
                                 good_contract(spread_percent=5.0), plan)
    assert decision.approved is False
    assert any("spread" in reason for reason in decision.reasons)


def test_thin_open_interest_blocks_the_alert():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(ist(11, 35), Candidate.CALL_CANDIDATE,
                                 good_contract(open_interest=100.0), plan)
    assert decision.approved is False
    assert any("open interest" in reason for reason in decision.reasons)


def test_missing_contract_data_blocks_rather_than_being_assumed():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(
        ist(11, 35), Candidate.CALL_CANDIDATE,
        good_contract(spread_percent=None, open_interest=None, volume=None), plan)
    assert decision.approved is False
    assert len(decision.reasons) >= 3


def test_a_mismatched_contract_type_is_refused():
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    decision = engine().evaluate(ist(11, 35), Candidate.CALL_CANDIDATE,
                                 good_contract(option_type=OptionType.PE), plan)
    assert decision.approved is False
    assert any("does not match" in reason for reason in decision.reasons)


def test_a_poor_reward_risk_blocks_the_alert():
    """Resistance immediately overhead caps target 1 and ruins the ratio."""
    settings = Settings(risk=RiskConfig(min_reward_risk=3.0))
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(resistance=24_925.0), settings)
    assert plan is not None
    assert plan.reward_risk < 3.0
    decision = RiskEngine(settings, DayState(day=date(2026, 9, 28))).evaluate(
        ist(11, 35), Candidate.CALL_CANDIDATE, good_contract(), plan)
    assert decision.approved is False
    assert any("reward/risk" in reason for reason in decision.reasons)


def test_a_missing_contract_or_plan_blocks_the_alert():
    risk_engine = engine()
    assert risk_engine.evaluate(ist(11, 35), Candidate.CALL_CANDIDATE, None, None).approved is False
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), Settings())
    assert risk_engine.evaluate(ist(11, 35), Candidate.CALL_CANDIDATE, None, plan).approved is False


def test_no_trade_is_never_sized():
    decision = engine().evaluate(ist(11, 35), Candidate.NO_TRADE, good_contract(), None)
    assert decision.approved is False
    assert decision.quantity == 0


def test_every_block_names_its_reason():
    """SIGNAL_BLOCKED without a cause is unusable in a post-mortem."""
    decision = engine().evaluate(ist(9, 20), Candidate.CALL_CANDIDATE,
                                 good_contract(spread_percent=9.0), None)
    assert decision.approved is False
    assert decision.reasons and all(isinstance(item, str) and item for item in decision.reasons)
    assert "BLOCKED" in decision.summary


# --------------------------------------------------------------------- sizing

def test_sizing_respects_the_per_trade_risk_budget():
    settings = Settings()
    risk_engine = RiskEngine(settings, DayState(day=date(2026, 9, 28)))
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), settings)
    assert plan is not None
    quantity, lots, risk_amount, stop_premium = risk_engine.size_position(
        good_contract(), plan)
    assert lots >= 1
    assert quantity == lots * settings.risk.lot_size
    assert risk_amount <= settings.risk.max_loss_per_trade
    assert 0 < stop_premium < good_contract().last_price


def test_sizing_without_delta_is_pessimistic():
    settings = Settings()
    risk_engine = RiskEngine(settings, DayState(day=date(2026, 9, 28)))
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), settings)
    assert plan is not None
    _, with_delta, _, _ = risk_engine.size_position(good_contract(delta=0.52), plan)
    _, without, _, _ = risk_engine.size_position(good_contract(delta=None), plan)
    assert without <= with_delta


def test_an_unaffordable_single_lot_blocks_the_alert():
    settings = Settings(risk=RiskConfig(paper_capital=10_000.0,
                                        max_risk_per_trade_percent=0.5))
    risk_engine = RiskEngine(settings, DayState(day=date(2026, 9, 28)))
    plan, _ = build_entry_plan(Direction.CALL, SPOT, technical(), structure(),
                               levels(), settings)
    decision = risk_engine.evaluate(ist(11, 35), Candidate.CALL_CANDIDATE,
                                    good_contract(), plan)
    assert decision.approved is False
    assert any("per-trade budget" in reason for reason in decision.reasons)


# ---------------------------------------------------------- contract selection

def liquid_chain(spot=SPOT, deltas=None):
    rows = []
    for offset in range(-3, 4):
        strike = spot + offset * 50
        rows.append(chain_row(strike, max(200.0 - offset * 45, 10.0),
                              max(60.0 + offset * 45, 10.0),
                              1_000_000, 1_000_000, spot=spot))
    chain = parse_chain(rows, UNDERLYING, "2026-10-01")
    return chain


def test_selection_prefers_a_liquid_responsive_contract():
    choice, rejections = contract_selector.select(
        Direction.CALL, SPOT, liquid_chain(), Settings())
    assert choice is not None
    assert choice.option_type is OptionType.CE
    assert choice.moneyness in ("ATM", "ITM", "OTM")
    assert choice.reasons
    assert choice.score > 0


def test_selection_returns_a_put_for_a_put_direction():
    choice, _ = contract_selector.select(Direction.PUT, SPOT, liquid_chain(), Settings())
    assert choice is not None and choice.option_type is OptionType.PE


def test_selection_records_why_alternatives_were_passed_over():
    choice, rejections = contract_selector.select(
        Direction.CALL, SPOT, liquid_chain(), Settings())
    assert choice is not None
    assert choice.rejected
    assert any("scored" in item for item in choice.rejected)


def test_illiquid_contracts_are_rejected_with_reasons():
    rows = [chain_row(SPOT, 120.0, 110.0, 100, 100)]      # OI far too low
    rows[0]["call_options"]["market_data"]["volume"] = 5
    chain = parse_chain(rows, UNDERLYING, "2026-10-01")
    choice, rejections = contract_selector.select(Direction.CALL, SPOT, chain, Settings())
    assert choice is None
    assert rejections and any("OI" in item or "volume" in item for item in rejections)


def test_an_abnormal_spread_is_rejected():
    rows = [chain_row(SPOT, 120.0, 110.0, 1_000_000, 1_000_000)]
    rows[0]["call_options"]["market_data"]["bid_price"] = 100.0
    rows[0]["call_options"]["market_data"]["ask_price"] = 140.0
    chain = parse_chain(rows, UNDERLYING, "2026-10-01")
    choice, rejections = contract_selector.select(Direction.CALL, SPOT, chain, Settings())
    assert choice is None
    assert any("spread" in item for item in rejections)


def test_a_cheap_low_delta_contract_is_not_chosen_for_being_cheap():
    """Stated requirement: never pick a contract simply because it is cheap."""
    rows = [
        chain_row(SPOT, 120.0, 110.0, 1_000_000, 1_000_000, spot=SPOT),
        chain_row(SPOT + 50, 3.0, 400.0, 1_000_000, 1_000_000, spot=SPOT),
    ]
    rows[1]["call_options"]["option_greeks"]["delta"] = 0.05   # lottery ticket
    chain = parse_chain(rows, UNDERLYING, "2026-10-01")
    choice, rejections = contract_selector.select(
        Direction.CALL, SPOT, chain, Settings(), each_side=1)
    assert choice is not None
    assert choice.strike == pytest.approx(SPOT)
    assert any("delta" in item for item in choice.rejected + tuple(rejections))


def test_selection_without_a_chain_explains_itself():
    choice, rejections = contract_selector.select(Direction.CALL, SPOT, None, Settings())
    assert choice is None
    assert rejections == ["option chain unavailable"]


def test_selection_handles_a_chain_missing_the_atm_strike():
    rows = [chain_row(SPOT - 200, 300.0, 20.0, 1_000_000, 1_000_000, spot=SPOT),
            chain_row(SPOT + 200, 20.0, 300.0, 1_000_000, 1_000_000, spot=SPOT)]
    chain = parse_chain(rows, UNDERLYING, "2026-10-01")
    choice, _ = contract_selector.select(Direction.CALL, SPOT, chain, Settings())
    assert choice is None or choice.strike in (SPOT - 200, SPOT + 200)


def test_refresh_price_updates_a_selected_contract():
    choice, _ = contract_selector.select(Direction.CALL, SPOT, liquid_chain(), Settings())
    assert choice is not None
    rows = [chain_row(choice.strike, 175.0, 60.0, 1_200_000, 900_000, spot=SPOT)]
    newer = parse_chain(rows, UNDERLYING, "2026-10-01")
    updated = contract_selector.refresh_price(choice, newer)
    assert updated.last_price == pytest.approx(175.0)
    assert updated.instrument_key == choice.instrument_key
    assert updated.strike == choice.strike


def test_refresh_price_is_a_no_op_without_data():
    choice, _ = contract_selector.select(Direction.CALL, SPOT, liquid_chain(), Settings())
    assert choice is not None
    assert contract_selector.refresh_price(choice, None) is choice
