"""Transaction charges, net paper P&L, and the blocked-signal what-if review."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.config.settings import RiskConfig, Settings
from app.market_data.models import Direction, ExitReason
from app.positions import charges, paper_position
from app.reports import blocked_review
from app.risk.risk_engine import RiskEngine
from app.storage import position_codec
from app.storage.csv_store import FILES, CsvStore

from tests.conftest import ist
from tests.test_positions import contract, make_position, plan

SETTINGS = Settings()
NO_CHARGES = Settings(risk=RiskConfig(charges_enabled=False))


def expected_order(premium, units, side):
    turnover = premium * units
    regulated = 20.0 + turnover * 0.0003503 + turnover * 0.000001
    tax = turnover * (0.0015 if side == charges.SELL else 0.00003)
    return regulated * 1.18 + tax


# ---------------------------------------------------------------- the model

def test_buy_order_pays_brokerage_fees_gst_and_stamp_duty():
    assert charges.order_charges(100.0, 65, charges.BUY, SETTINGS) == pytest.approx(
        expected_order(100.0, 65, charges.BUY))


def test_sell_order_pays_stt_instead_of_stamp_duty():
    sell = charges.order_charges(120.0, 65, charges.SELL, SETTINGS)
    assert sell == pytest.approx(expected_order(120.0, 65, charges.SELL))
    assert sell > charges.order_charges(120.0, 65, charges.BUY, SETTINGS)


def test_a_typical_one_lot_round_trip_costs_tens_of_rupees():
    cost = charges.round_trip_charges(150.0, 160.0, 65, SETTINGS)
    assert 55.0 < cost < 90.0


def test_charges_can_be_disabled_and_ignore_empty_orders():
    assert charges.order_charges(100.0, 65, charges.BUY, NO_CHARGES) == 0.0
    assert charges.order_charges(None, 65, charges.SELL, SETTINGS) == 0.0
    assert charges.order_charges(100.0, 0, charges.SELL, SETTINGS) == 0.0
    with pytest.raises(ValueError):
        charges.order_charges(100.0, 65, "HOLD", SETTINGS)


# ------------------------------------------------------- positions are net

def test_closed_position_pnl_is_net_of_both_orders():
    position = paper_position.open_position(
        position_id="P1", direction=Direction.CALL, opened_at=ist(11, 35),
        entry_spot=24_900.0, contract=contract(), plan=plan(), quantity=150, lots=2,
        stop_premium=80.0, thesis=(), evidence=(), confidence=make_position().confidence,
        settings=SETTINGS)
    entry_charges = expected_order(121.0, 150, charges.BUY)
    assert position.charges == pytest.approx(entry_charges)

    paper_position.close_position(position, 131.0, 24_950.0, ExitReason.TARGET,
                                  ist(12, 5), SETTINGS)
    total = entry_charges + expected_order(131.0, 150, charges.SELL)
    assert position.gross_pnl == pytest.approx(1_500.0)
    assert position.charges == pytest.approx(total)
    assert position.total_pnl == pytest.approx(1_500.0 - total)


def test_partial_exit_pays_its_own_sell_order():
    position = make_position()          # opened without settings: no entry charges
    paper_position.apply_partial_exit(position, 131.0, 0.5, ist(12, 0), SETTINGS)
    first = expected_order(131.0, 75, charges.SELL)
    assert position.charges == pytest.approx(first)
    paper_position.close_position(position, 125.0, 24_940.0, ExitReason.TRAILING_STOP,
                                  ist(12, 30), SETTINGS)
    assert position.charges == pytest.approx(first + expected_order(125.0, 75, charges.SELL))


def test_without_settings_positions_behave_as_before():
    position = make_position()
    paper_position.close_position(position, 131.0, 24_950.0, ExitReason.TARGET, ist(12, 5))
    assert position.charges == 0.0
    assert position.total_pnl == position.gross_pnl


def test_charges_survive_restart_recovery_and_old_state_still_loads():
    position = make_position()
    position.charges = 33.5
    restored = position_codec.decode(position_codec.encode(position))
    assert restored.charges == 33.5

    old = position_codec.encode(position).replace(',"charges":33.5', "")
    assert position_codec.decode(old).charges == 0.0


def test_position_sizing_counts_charges_against_the_risk_budget():
    """A budget that covers one lot's premium risk but not its charges buys nothing."""
    chosen, entry_plan = contract(), plan()
    plain = RiskEngine(Settings(risk=RiskConfig(charges_enabled=False)))
    plain.lot_size_override = 65
    _, plain_lots, plain_risk, _ = plain.size_position(chosen, entry_plan)
    assert plain_lots >= 1
    premium_risk = plain_risk / plain_lots          # one lot, premium only

    capital = (premium_risk + 10.0) * 100.0      # budget = premium risk + 10
    tight = RiskEngine(Settings(risk=RiskConfig(paper_capital=capital)))
    tight.lot_size_override = 65
    assert tight.size_position(chosen, entry_plan)[1] == 0
    loose = RiskEngine(Settings(risk=RiskConfig(paper_capital=capital * 2)))
    loose.lot_size_override = 65
    quantity, lots, risk_amount, _ = loose.size_position(chosen, entry_plan)
    assert lots >= 1 and risk_amount > premium_risk * lots


# ------------------------------------------------------ blocked-signal review

DAY = date(2026, 9, 28)
KEY = "NSE_FO|CE24900"


def row(name, **values):
    return tuple(values.get(column) for column in FILES[name])


def blocked_signal(minute, hour=10, **extra):
    stamp = ist(hour, minute)
    values = dict(timestamp=stamp.isoformat(), candle_start=(stamp - timedelta(minutes=5)).isoformat(),
                  candidate="CALL_CANDIDATE", ai_decision="CALL_SETUP",
                  final_decision="SIGNAL_BLOCKED", selected_contract=KEY, strike="24900",
                  option_type="CE", stop="24860", target1="24980", risk_decision="BLOCKED",
                  risk_reasons="reward/risk 1.22 below the minimum 1.50")
    values.update(extra)
    return row("signals.csv", **values)


def quote(hour, minute, spot, bid, ask):
    return row("option_chain.csv", timestamp=ist(hour, minute).isoformat(),
               expiry="2026-10-01", spot=spot, strike=24_900, ce_instrument_key=KEY,
               ce_ltp=(bid + ask) / 2, ce_bid=bid, ce_ask=ask)


@pytest.fixture
def store(settings):
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    return store


def test_a_blocked_call_that_reaches_its_target_is_priced_net(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [
        quote(10, 1, 24_900, 119, 120), quote(10, 20, 24_950, 140, 141),
        quote(10, 40, 24_985, 160, 161), quote(11, 30, 24_900, 110, 111)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "TARGET"
    assert outcome.entry_premium == 120 and outcome.exit_premium == 160
    assert outcome.stage == "RISK"
    assert outcome.net_per_lot == pytest.approx(
        40 * 65 - charges.round_trip_charges(120, 160, 65, settings))
    assert outcome.after[:2] == (119, 140)   # newest bid at +15 and +30 minutes
    assert outcome.best_premium == 160


def test_a_blocked_call_that_hits_its_stop_records_the_loss(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [
        quote(10, 1, 24_900, 119, 120), quote(10, 10, 24_855, 95, 96),
        quote(10, 30, 24_990, 170, 171)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "STOP"
    assert outcome.exit_premium == 95
    assert outcome.net_per_lot < -25 * 65


def test_without_a_prompt_quote_the_what_if_is_unpriced(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 10, 24_900, 119, 120)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "UNPRICED" and outcome.net_per_lot is None


def test_traded_held_and_after_hours_rows_are_not_what_ifs(store, settings):
    store.append("signals.csv", [
        blocked_signal(0, final_decision="BUY_CALL_ALERT"),
        blocked_signal(5, final_decision="HOLD"),
        blocked_signal(15, hour=15),                       # after the 15:10 exit
        # An ordinary no-trade bar has no would-be contract to price.
        blocked_signal(10, candidate="NO_TRADE", final_decision="NO_TRADE",
                       risk_decision="", selected_contract="", option_type=""),
    ])
    store.append("option_chain.csv", [quote(10, 1, 24_900, 119, 120)])
    assert blocked_review.evaluate(settings, store, lot_size=65) == []


def test_an_ai_veto_is_reviewed_as_its_own_stage(store, settings):
    store.append("signals.csv", [blocked_signal(0, final_decision="SIGNAL_BLOCKED",
                                                ai_decision="NO_TRADE", risk_decision="",
                                                risk_reasons="")])
    store.append("option_chain.csv", [quote(10, 1, 24_900, 119, 120),
                                      quote(10, 30, 24_985, 160, 161)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.stage == "AI" and outcome.outcome == "TARGET"


def test_a_filtered_setup_is_priced_from_its_recorded_contract(store, settings):
    """Candidate column reads NO_TRADE; the CE contract fixes the direction."""
    store.append("signals.csv", [blocked_signal(
        0, candidate="NO_TRADE", final_decision="NO_TRADE", ai_decision="",
        risk_decision="", risk_reasons="chasing an extended move: 250 points")])
    store.append("option_chain.csv", [quote(10, 1, 24_900, 119, 120),
                                      quote(10, 20, 24_850, 90, 91)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.stage == "FILTER" and outcome.direction == "CALL"
    assert outcome.outcome == "STOP"
    assert "FILTER: chasing an extended move: # points" in blocked_review.render([outcome])


def test_review_is_persisted_once_and_rendered_with_grouped_reasons(store, settings):
    store.append("signals.csv", [blocked_signal(0), blocked_signal(5,
                 risk_reasons="reward/risk 0.95 below the minimum 1.50")])
    store.append("option_chain.csv", [quote(10, 1, 24_900, 119, 120),
                                      quote(10, 6, 24_900, 119, 120),
                                      quote(10, 30, 24_985, 160, 161)])
    blocked_review.write(settings, store, lot_size=65)
    outcomes = blocked_review.write(settings, store, lot_size=65)
    assert len(store.read("blocked_outcomes.csv")) == 2
    text = blocked_review.render(outcomes)
    assert "RISK: reward/risk # below the minimum #: n=2" in text
    assert "2 positive sampled outcomes" in text
    assert "not all production exits" in text
