"""Paper position lifecycle and exit engine priority."""

from datetime import time as dtime

import pytest

from app.config.settings import RiskConfig, Settings
from app.market_data.models import (
    Confidence, ContractChoice, Direction, EntryPlan, ExitAction, ExitReason,
    HealthReport, LevelSet, MarketStructure, MarketSnapshot, OIInterpretation,
    OptionMetrics, OptionType, PaperPosition, Regime, StructureSnapshot,
    TechnicalSnapshot, VolatilityBand, VolatilitySnapshot,
)
from app.positions import exit_engine, paper_position

from tests.conftest import ist


ENTRY_SPOT = 24_900.0
SETTINGS = Settings()


def contract(**overrides) -> ContractChoice:
    base = dict(
        instrument_key="NSE_FO|CE24900", trading_symbol="NIFTY 24900 CE",
        expiry="2026-10-01", strike=24_900.0, option_type=OptionType.CE,
        last_price=120.0, bid_price=119.0, ask_price=121.0, spread=2.0,
        spread_percent=1.67, volume=500_000, open_interest=1_500_000.0,
        implied_volatility=13.5, delta=0.52, theta=-8.0,
    )
    base.update(overrides)
    return ContractChoice(**base)


def plan(direction=Direction.CALL) -> EntryPlan:
    if direction is Direction.CALL:
        return EntryPlan(direction, 24_896.0, 24_908.0, 24_875.0, 24_869.0,
                         24_972.0, 25_020.0, 2.32, ("swing low",))
    return EntryPlan(direction, 24_892.0, 24_904.0, 24_925.0, 24_931.0,
                     24_828.0, 24_780.0, 2.32, ("swing high",))


def make_position(direction=Direction.CALL, stop_premium=80.0, **overrides):
    option_type = OptionType.CE if direction is Direction.CALL else OptionType.PE
    return paper_position.open_position(
        position_id="P1", direction=direction, opened_at=ist(11, 35),
        entry_spot=ENTRY_SPOT, contract=contract(option_type=option_type, **overrides),
        plan=plan(direction), quantity=150, lots=2, stop_premium=stop_premium,
        thesis=("higher highs and higher lows",), evidence=("structure",),
        confidence=Confidence.MODERATE,
    )


def snapshot(spot=ENTRY_SPOT, minute=45, hour=11,
             structure=MarketStructure.HH_HL, vwap=24_870.0, histogram=6.0,
             bias="BULLISH", band=VolatilityBand.NORMAL,
             vix_change_percent=-1.0, failed_breakout=False,
             call_reading=OIInterpretation.INCONCLUSIVE,
             call_resistance=25_200.0) -> MarketSnapshot:
    return MarketSnapshot(
        timestamp=ist(hour, minute), candle_start=ist(hour, minute - 5), spot=spot,
        underlying_key="NSE_INDEX|Nifty 50", expiry="2026-10-01",
        regime=Regime.TRENDING_UP,
        structure=StructureSnapshot(structure=structure, failed_breakout=failed_breakout,
                                    last_swing_low=24_875.0, last_swing_high=24_960.0),
        technical=TechnicalSnapshot(vwap=vwap, atr=40.0, macd_histogram=histogram,
                                   ready=True),
        levels=LevelSet(),
        volatility=VolatilitySnapshot(vix=13.0, band=band,
                                      vix_change_percent=vix_change_percent),
        option_metrics=OptionMetrics(atm_strike=24_900.0, bias=bias,
                                     bias_reasons=("OI shifted",),
                                     call_oi_interpretation=call_reading,
                                     call_resistance=call_resistance),
        option_chain=None, health=HealthReport(),
    )


# ------------------------------------------------------------------ fill model

def test_an_entry_pays_the_ask():
    position = make_position()
    assert position.entry_premium == pytest.approx(121.0)


def test_an_entry_falls_back_to_ltp_without_a_quote():
    assert paper_position.entry_fill_price(
        contract(ask_price=None)) == pytest.approx(120.0)


def test_an_exit_receives_the_bid():
    assert paper_position.exit_fill_price(contract()) == pytest.approx(119.0)
    assert paper_position.exit_fill_price(
        contract(bid_price=None)) == pytest.approx(120.0)


def test_paying_the_spread_both_ways_makes_a_flat_trade_a_small_loss():
    """The fill model must not flatter the strategy."""
    position = make_position()
    realised = paper_position.close_position(
        position, paper_position.exit_fill_price(contract()), ENTRY_SPOT,
        ExitReason.TIME_EXIT, ist(12, 30))
    assert realised < 0
    assert realised == pytest.approx((119.0 - 121.0) * 150)


# ------------------------------------------------------------- position record

def test_a_new_position_stores_the_full_thesis():
    position = make_position()
    assert position.is_open is True
    assert position.remaining_quantity == 150
    assert position.thesis == ("higher highs and higher lows",)
    assert position.confidence is Confidence.MODERATE
    assert position.plan.target1 == pytest.approx(24_972.0)
    assert position.highest_premium == pytest.approx(position.entry_premium)


def test_unrealised_pnl_tracks_the_premium():
    position = make_position()
    assert position.unrealised_pnl(141.0) == pytest.approx((141.0 - 121.0) * 150)
    assert position.unrealised_pnl(None) is None
    assert position.unrealised_pnl_percent(141.0) == pytest.approx(
        (141.0 - 121.0) / 121.0 * 100)


def test_excursion_tracking_records_extremes():
    position = make_position()
    paper_position.update_excursion(position, 24_950.0, 150.0)
    paper_position.update_excursion(position, 24_860.0, 100.0)
    assert position.highest_spot == pytest.approx(24_950.0)
    assert position.lowest_spot == pytest.approx(24_860.0)
    assert position.highest_premium == pytest.approx(150.0)


def test_a_position_id_is_descriptive():
    generated = paper_position.new_position_id(ist(11, 35), Direction.CALL, 24_900.0)
    assert generated == "20260928-1135-CALL-24900"


def test_refresh_contract_updates_quotes_but_not_identity():
    position = make_position()
    paper_position.refresh_contract(position, contract(last_price=175.0, bid_price=174.0))
    assert position.contract.last_price == pytest.approx(175.0)
    assert position.contract.instrument_key == "NSE_FO|CE24900"
    assert position.entry_premium == pytest.approx(121.0)     # unchanged


def test_refresh_contract_ignores_a_different_instrument():
    position = make_position()
    paper_position.refresh_contract(position, contract(instrument_key="NSE_FO|OTHER",
                                                      last_price=9.0))
    assert position.contract.last_price == pytest.approx(120.0)


# ------------------------------------------------------------- trailing stops

def test_the_trailing_stop_arms_only_after_a_favourable_move():
    position = make_position()
    assert paper_position.update_trailing_stop(position, 24_910.0, 40.0, SETTINGS) is False
    assert position.trailing_stop is None
    # 1.5 ATR = 60 points of progress required.
    assert paper_position.update_trailing_stop(position, 24_965.0, 40.0, SETTINGS) is True
    assert position.trailing_stop == pytest.approx(24_965.0 - 48.0)


def test_the_trailing_stop_only_ever_tightens():
    position = make_position()
    paper_position.update_trailing_stop(position, 24_990.0, 40.0, SETTINGS)
    tightened = position.trailing_stop
    assert paper_position.update_trailing_stop(position, 24_930.0, 40.0, SETTINGS) is False
    assert position.trailing_stop == pytest.approx(tightened)


def test_the_put_trailing_stop_mirrors_the_call_one():
    position = make_position(Direction.PUT)
    assert paper_position.update_trailing_stop(position, 24_835.0, 40.0, SETTINGS) is True
    assert position.trailing_stop == pytest.approx(24_835.0 + 48.0)
    assert paper_position.update_trailing_stop(position, 24_890.0, 40.0, SETTINGS) is False


def test_the_effective_stop_is_the_tighter_of_the_two():
    position = make_position()
    assert paper_position.effective_stop(position) == pytest.approx(24_869.0)
    position.trailing_stop = 24_940.0
    assert paper_position.effective_stop(position) == pytest.approx(24_940.0)


def test_no_trailing_stop_without_atr():
    position = make_position()
    assert paper_position.update_trailing_stop(position, 25_100.0, None, SETTINGS) is False


# ------------------------------------------------------------- partial exits

def test_a_partial_exit_keeps_whole_lots():
    position = make_position()      # 2 lots, 150 units
    realised = paper_position.apply_partial_exit(position, 160.0, 0.5, ist(12, 0))
    assert position.remaining_quantity == 75
    assert position.partial_exit_done is True
    assert realised == pytest.approx((160.0 - 121.0) * 75)
    assert position.is_open is True


def test_a_single_lot_partial_becomes_a_full_exit():
    """A fractional lot cannot exist, so the instruction must not vanish."""
    position = paper_position.open_position(
        "P2", Direction.CALL, ist(11, 35), ENTRY_SPOT, contract(), plan(),
        quantity=75, lots=1, stop_premium=80.0, thesis=(), evidence=(),
        confidence=Confidence.LOW)
    paper_position.apply_partial_exit(position, 160.0, 0.5, ist(12, 0))
    assert position.remaining_quantity == 0
    assert position.is_open is False


def test_total_pnl_combines_partial_and_final():
    position = make_position()
    paper_position.apply_partial_exit(position, 160.0, 0.5, ist(12, 0))
    paper_position.close_position(position, 140.0, 24_960.0, ExitReason.TRAILING_STOP,
                                 ist(13, 0))
    assert position.total_pnl == pytest.approx(
        (160.0 - 121.0) * 75 + (140.0 - 121.0) * 75)


def test_closing_twice_is_idempotent():
    position = make_position()
    first = paper_position.close_position(position, 100.0, 24_870.0,
                                         ExitReason.STOP_LOSS, ist(12, 0))
    second = paper_position.close_position(position, 50.0, 24_800.0,
                                          ExitReason.STOP_LOSS, ist(12, 30))
    assert first == second
    assert position.exit_reason is ExitReason.STOP_LOSS


def test_closing_without_a_premium_records_no_pnl_rather_than_guessing():
    position = make_position()
    paper_position.close_position(position, None, 24_870.0,
                                 ExitReason.END_OF_DAY_EXIT, ist(15, 10))
    assert position.realised_pnl == 0.0
    assert position.exit_premium is None
    assert position.is_open is False


# --------------------------------------------------------- hard exit priority

def test_the_mandatory_exit_time_beats_everything():
    position = make_position()
    # A perfect-looking trade, but the clock has run out.
    decision = exit_engine.evaluate(position, snapshot(spot=25_100.0, hour=15, minute=15),
                                    premium=250.0, settings=SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.END_OF_DAY_EXIT
    assert decision.hard is True


def test_the_premium_stop_is_a_hard_exit():
    position = make_position(stop_premium=100.0)
    decision = exit_engine.evaluate(position, snapshot(), premium=99.0, settings=SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.STOP_LOSS
    assert decision.hard is True


def test_a_large_premium_loss_exits_even_with_spot_intact():
    """Option decay can outrun a spot-based stop."""
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=24_905.0),
                                    premium=60.0, settings=SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.STOP_LOSS
    assert any("lost" in item for item in decision.evidence)


def test_the_underlying_stop_is_a_hard_exit():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=24_860.0),
                                    premium=115.0, settings=SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.STOP_LOSS
    assert decision.hard is True


def test_a_trailing_stop_breach_is_labelled_as_such():
    position = make_position(stop_premium=None)
    position.trailing_stop = 24_940.0
    decision = exit_engine.evaluate(position, snapshot(spot=24_935.0),
                                    premium=118.0, settings=SETTINGS)
    assert decision.reason is ExitReason.TRAILING_STOP
    assert decision.hard is True


def test_a_put_stop_triggers_on_a_rise():
    position = make_position(Direction.PUT, stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=24_940.0),
                                    premium=115.0, settings=SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.STOP_LOSS


# ----------------------------------------------------------------- targets

def test_target_two_closes_the_position():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=25_030.0),
                                    premium=200.0, settings=SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.TARGET


def test_target_one_takes_a_partial():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=24_975.0),
                                    premium=160.0, settings=SETTINGS)
    assert decision.action is ExitAction.PARTIAL_EXIT
    assert decision.fraction == pytest.approx(0.5)


def test_target_one_is_not_taken_twice():
    position = make_position(stop_premium=None)
    position.partial_exit_done = True
    decision = exit_engine.evaluate(position, snapshot(spot=24_975.0),
                                    premium=160.0, settings=SETTINGS)
    assert decision.action is ExitAction.HOLD


# ---------------------------------------------------------------- soft exits

def test_structure_invalidation_exits_a_call():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(structure=MarketStructure.LH_LL), 118.0, SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.STRUCTURE_INVALIDATED
    assert decision.hard is False


def test_structure_invalidation_exits_a_put():
    position = make_position(Direction.PUT, stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(structure=MarketStructure.HH_HL, vwap=24_930.0,
                           histogram=-1.0, bias="NEUTRAL"),
        118.0, SETTINGS)
    assert decision.reason is ExitReason.STRUCTURE_INVALIDATED


def test_a_failed_breakout_invalidates_the_thesis():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(failed_breakout=True), 118.0, SETTINGS)
    assert decision.reason is ExitReason.STRUCTURE_INVALIDATED


def test_vwap_invalidation_exits():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(spot=24_890.0, vwap=24_930.0,
                           structure=MarketStructure.RANGE), 115.0, SETTINGS)
    assert decision.reason is ExitReason.VWAP_INVALIDATION


def candles_with_tail(rise_bars: int, tail: list[float]):
    """Closed 5-minute candles: a steady rise, then the given tail of moves."""
    from datetime import timedelta
    from app.market_data.models import Candle

    start = ist(9, 15)
    price, out = 24_500.0, []
    moves = [3.0] * rise_bars + tail
    for index, move in enumerate(moves):
        close = price + move
        out.append(Candle("NSE_INDEX|Nifty 50", start + timedelta(minutes=5 * index), 5,
                          price, max(price, close) + 1, min(price, close) - 1, close,
                          closed=True))
        price = close
    return tuple(out)


def momentum_snapshot(tail: list[float]):
    """A snapshot whose candles and full-history histogram agree in sign."""
    from dataclasses import replace

    candles = candles_with_tail(60, tail)
    base = replace(snapshot(structure=MarketStructure.RANGE), candles_5m=candles)
    _, current = exit_engine._histograms(base, SETTINGS)
    return replace(base, technical=replace(base.technical, macd_histogram=current))


def test_momentum_reversal_exits_after_two_confirmed_bars():
    snap = momentum_snapshot([-15.0, -15.0, -15.0, -15.0])
    previous, current = exit_engine._histograms(snap, SETTINGS)
    assert previous < 0 and current <= -40.0 * 0.05     # precondition: ATR 40
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snap, 118.0, SETTINGS)
    assert decision.reason is ExitReason.MOMENTUM_REVERSAL
    assert "two bars" in decision.evidence[0]


def test_a_single_bar_macd_wobble_does_not_exit():
    """Regression: the old rule exited on any single reading below zero."""
    snap = momentum_snapshot([-12.0])
    previous, current = exit_engine._histograms(snap, SETTINGS)
    assert previous >= 0 > current                       # precondition: first bar flips
    position = make_position(stop_premium=None)
    assert exit_engine.evaluate(position, snap, 118.0, SETTINGS).action is ExitAction.HOLD


def test_a_tiny_negative_histogram_does_not_exit():
    from dataclasses import replace
    snap = momentum_snapshot([-15.0, -15.0, -15.0, -15.0])
    tiny = replace(snap, technical=replace(snap.technical, macd_histogram=-0.5))
    position = make_position(stop_premium=None)
    assert exit_engine.evaluate(position, tiny, 118.0, SETTINGS).action is ExitAction.HOLD


def test_soft_exits_wait_out_the_grace_period():
    """Five minutes after entry, a soft exit condition alone does not close."""
    position = make_position(stop_premium=None)         # opened 11:35
    decision = exit_engine.evaluate(
        position, snapshot(minute=40, structure=MarketStructure.LH_LL), 118.0, SETTINGS)
    assert decision.action is ExitAction.HOLD


def test_soft_exits_apply_once_the_grace_period_ends():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(minute=45, structure=MarketStructure.LH_LL), 118.0, SETTINGS)
    assert decision.reason is ExitReason.STRUCTURE_INVALIDATED


def test_a_clearly_failing_trade_can_still_be_cut_early():
    """Losing over half its planned risk overrides the grace period."""
    position = make_position(stop_premium=100.0)        # entry 121, risk 21
    decision = exit_engine.evaluate(
        position, snapshot(minute=40, structure=MarketStructure.LH_LL), 110.0, SETTINGS)
    assert decision.reason is ExitReason.STRUCTURE_INVALIDATED


def test_hard_stops_are_never_delayed_by_the_grace_period():
    position = make_position(stop_premium=100.0)
    decision = exit_engine.evaluate(position, snapshot(minute=40), 99.0, SETTINGS)
    assert decision.reason is ExitReason.STOP_LOSS and decision.hard is True


def test_the_grace_period_is_configurable():
    settings = Settings(risk=RiskConfig(soft_exit_min_hold_minutes=0))
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(minute=40, structure=MarketStructure.LH_LL), 118.0, settings)
    assert decision.reason is ExitReason.STRUCTURE_INVALIDATED


def test_option_chain_reversal_exits():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(structure=MarketStructure.RANGE, bias="BEARISH"),
        118.0, SETTINGS)
    assert decision.reason is ExitReason.OPTION_CHAIN_REVERSAL


def test_call_writing_just_overhead_exits():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(structure=MarketStructure.RANGE, bias="NEUTRAL",
                           call_reading=OIInterpretation.SHORT_BUILDUP,
                           call_resistance=24_920.0),
        118.0, SETTINGS)
    assert decision.reason is ExitReason.OPTION_CHAIN_REVERSAL


def test_a_volatility_event_exits():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(structure=MarketStructure.RANGE,
                           band=VolatilityBand.EXTREME), 118.0, SETTINGS)
    assert decision.reason is ExitReason.VOLATILITY_EVENT


def test_a_vix_spike_exits():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(structure=MarketStructure.RANGE,
                           vix_change_percent=20.0), 118.0, SETTINGS)
    assert decision.reason is ExitReason.VOLATILITY_EVENT


def test_stagnation_produces_a_time_exit():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(
        position, snapshot(spot=24_905.0, hour=12, minute=30,
                           structure=MarketStructure.RANGE), 118.0, SETTINGS)
    assert decision.reason is ExitReason.TIME_EXIT


# -------------------------------------------------------------------- holding

def test_an_intact_thesis_holds():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=24_930.0),
                                    premium=140.0, settings=SETTINGS)
    assert decision.action is ExitAction.HOLD
    assert decision.exiting is False
    assert any("thesis intact" in item for item in decision.evidence)


def test_a_closed_position_always_holds():
    position = make_position()
    paper_position.close_position(position, 100.0, 24_870.0, ExitReason.STOP_LOSS,
                                  ist(12, 0))
    assert exit_engine.evaluate(position, snapshot(), 100.0, SETTINGS).action is ExitAction.HOLD


def test_a_missing_premium_does_not_prevent_evaluation():
    position = make_position(stop_premium=None)
    decision = exit_engine.evaluate(position, snapshot(spot=24_930.0), None, SETTINGS)
    assert decision.action is ExitAction.HOLD


def test_every_exit_decision_carries_evidence():
    position = make_position(stop_premium=None)
    for spot in (24_860.0, 24_930.0, 24_975.0, 25_030.0):
        decision = exit_engine.evaluate(position, snapshot(spot=spot), 130.0, SETTINGS)
        assert decision.evidence


def test_mandatory_close_is_always_a_hard_exit():
    decision = exit_engine.mandatory_close(make_position(), snapshot(), 120.0, SETTINGS)
    assert decision.action is ExitAction.EXIT
    assert decision.reason is ExitReason.END_OF_DAY_EXIT
    assert decision.hard is True


def test_the_mandatory_exit_time_is_configurable():
    # The whole session window has to stay ordered, so the cutoff moves too.
    settings = Settings(risk=RiskConfig(new_entry_cutoff_time=dtime(13, 30),
                                        mandatory_exit_time=dtime(14, 0)))
    position = make_position()
    decision = exit_engine.evaluate(position, snapshot(spot=25_000.0, hour=14, minute=5),
                                    250.0, settings)
    assert decision.reason is ExitReason.END_OF_DAY_EXIT


def test_an_inconsistent_session_window_is_refused_by_configuration():
    """MANDATORY_EXIT before NEW_ENTRY_CUTOFF is a configuration error."""
    from app.config.settings import ConfigurationError
    with pytest.raises(ConfigurationError, match="Session times"):
        Settings(risk=RiskConfig(mandatory_exit_time=dtime(14, 0)))
