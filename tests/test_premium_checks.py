"""Premium confirmation, IV rank, and what-if contracts for filtered setups."""

import pytest

from app.analysis import regime as regime_module
from app.config.settings import Settings, StrategyConfig
from app.market_data.models import (
    Candidate, Direction, MarketStructure, OptionChainSnapshot, OptionLeg,
    OptionMetrics, OptionStrike, OptionType, Regime, VolatilityBand,
    VolatilitySnapshot,
)
from app.options import premium_checks
from app.risk.risk_engine import RiskEngine

from tests.conftest import ist
from tests.test_positions import contract
from tests.test_signals import (
    SETTINGS, bullish_chain, bullish_technical, decide, wide_structure,
)

KEY = "NSE_FO|CE24900"


def chain(minute, spot, bid, ask, delta=0.5, hour=11):
    leg = OptionLeg(instrument_key=KEY, option_type=OptionType.CE, last_price=(bid + ask) / 2,
                    bid_price=bid, ask_price=ask, delta=delta)
    return OptionChainSnapshot(underlying_key="NSE_INDEX|Nifty 50", expiry="2026-10-01",
                               fetched_at=ist(hour, minute), spot=spot,
                               strikes=(OptionStrike(24_900.0, "2026-10-01", call=leg),))


def now_contract(bid, ask, delta=0.5):
    return contract(bid_price=bid, ask_price=ask, last_price=(bid + ask) / 2, delta=delta)


def confirm(previous, current, chosen, direction=Direction.CALL, atr=40.0,
            settings=SETTINGS):
    return premium_checks.premium_confirmation(chosen, direction, previous, current,
                                               atr, settings)


# ----------------------------------------------------- premium confirmation

def test_a_premium_that_kept_pace_with_delta_confirms():
    """NIFTY +40 at delta 0.5 implies about +20; +18 is confirmation."""
    assert confirm(chain(30, 24_860, 100, 101), chain(35, 24_900, 118, 119),
                   now_contract(118, 119)) is None


def test_a_premium_that_lagged_a_favourable_move_is_refused():
    """NIFTY +40 but the call gained only 3: sellers or IV are absorbing it."""
    reason = confirm(chain(30, 24_860, 100, 101), chain(35, 24_900, 103, 104),
                     now_contract(103, 104))
    assert reason is not None and "premium not confirming" in reason
    assert "+3.0" in reason


def test_a_put_is_judged_on_a_falling_market():
    previous = chain(30, 24_940, 100, 101, delta=-0.5)
    current = chain(35, 24_900, 102, 103, delta=-0.5)
    assert confirm(previous, current, now_contract(102, 103, delta=-0.5),
                   Direction.PUT) is not None


def test_no_meaningful_move_means_nothing_to_confirm():
    """5 points is under 0.25 ATR of 40; a flat premium says nothing."""
    assert confirm(chain(30, 24_895, 100, 101), chain(35, 24_900, 100, 101),
                   now_contract(100, 101)) is None


def test_an_adverse_move_is_not_this_checks_business():
    assert confirm(chain(30, 24_940, 100, 101), chain(35, 24_900, 90, 91),
                   now_contract(90, 91)) is None


@pytest.mark.parametrize("previous", [
    None,
    chain(35, 24_860, 100, 101),            # same read, no elapsed time
    chain(10, 24_860, 100, 101),            # 25 minutes old
])
def test_missing_or_unusable_history_never_blocks(previous):
    assert confirm(previous, chain(35, 24_900, 103, 104), now_contract(103, 104)) is None


def test_without_delta_the_check_stands_aside():
    assert confirm(chain(30, 24_860, 100, 101, delta=None),
                   chain(35, 24_900, 103, 104, delta=None),
                   now_contract(103, 104, delta=None)) is None


def test_premium_confirmation_can_be_disabled():
    off = Settings(strategy=StrategyConfig(premium_confirm_min_ratio=0.0))
    assert confirm(chain(30, 24_860, 100, 101), chain(35, 24_900, 103, 104),
                   now_contract(103, 104), settings=off) is None


# ------------------------------------------------------------------ IV rank

def test_vix_percentile_counts_closes_strictly_below():
    assert premium_checks.vix_percentile(15.0, [10, 12, 15, 20]) == (50.0, 4)
    assert premium_checks.vix_percentile(None, [10, 12]) == (None, 2)
    assert premium_checks.vix_percentile(15.0, []) == (None, 0)


def rich_volatility(rank, days=252):
    return regime_module.classify_volatility(
        22.0, 0.5, 2.0, None, 40.0, 24_900.0, 18.0, StrategyConfig(),
        vix_percentile=rank, vix_history_days=days)


def test_expensive_options_block_new_entries():
    reason = premium_checks.iv_rank_block(rich_volatility(95.0), SETTINGS)
    assert reason is not None and "options are expensive" in reason


def test_iv_rank_is_shown_in_the_volatility_reasons():
    assert any("IV rank" in item for item in rich_volatility(95.0).reasons)


@pytest.mark.parametrize("rank,days", [(70.0, 252), (95.0, 20), (None, 252)])
def test_normal_rank_or_thin_history_does_not_block(rank, days):
    assert premium_checks.iv_rank_block(rich_volatility(rank, days), SETTINGS) is None


def test_iv_rank_block_can_be_disabled():
    off = Settings(strategy=StrategyConfig(iv_rank_max_percentile=0.0))
    assert premium_checks.iv_rank_block(rich_volatility(99.0), off) is None


def test_market_blocks_are_final_risk_reasons():
    engine = RiskEngine(SETTINGS)
    decision = engine.evaluate(ist(11, 35), Candidate.CALL_CANDIDATE, None, None,
                               ["options are expensive: test"])
    assert not decision.approved
    assert decision.reasons[0] == "options are expensive: test"


# ------------------------------------------------ filtered what-if candidates

def test_a_filter_rejection_remembers_the_side_the_evidence_chose():
    technical = bullish_technical(day_low=24_650.0, day_high=24_910.0)
    decision = decide(technical, wide_structure(), bullish_chain(),
                      regime=Regime.TRENDING_UP)
    assert decision.candidate is Candidate.NO_TRADE
    assert decision.filtered_candidate is Candidate.CALL_CANDIDATE


def test_weak_evidence_is_not_a_what_if():
    strict = Settings(strategy=StrategyConfig(signal_min_score=99.0, signal_min_margin=1.0))
    decision = decide(bullish_technical(), wide_structure(), bullish_chain(),
                      settings=strict)
    assert decision.filtered_candidate is None
