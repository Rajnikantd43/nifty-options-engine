"""Contract discovery, chain parsing and option analytics."""

from datetime import date

import pytest

from app.broker.upstox import BrokerDataError
from app.config.settings import InstrumentConfig, Settings
from app.market_data.models import OIInterpretation, OptionLeg, OptionType
from app.options import contracts as contracts_module
from app.options import option_chain, option_metrics

from tests.conftest import ist


UNDERLYING = "NSE_INDEX|Nifty 50"


def contract_row(strike, option_type, expiry="2026-10-01", key=None):
    return {
        "name": "NIFTY", "segment": "NSE_FO", "exchange": "NSE",
        "expiry": expiry, "instrument_key": key or f"NSE_FO|{option_type}{int(strike)}",
        "exchange_token": "1", "trading_symbol": f"NIFTY {strike} {option_type}",
        "tick_size": 0.05, "lot_size": 75, "instrument_type": option_type,
        "strike_price": strike, "underlying_key": UNDERLYING,
        "underlying_symbol": "NIFTY", "minimum_lot": 75, "weekly": True,
    }


def chain_row(strike, call_ltp, put_ltp, call_oi, put_oi,
              call_prev_oi=None, put_prev_oi=None, call_close=None, put_close=None,
              expiry="2026-10-01", greeks=True, spot=24_900.0):
    def side(ltp, oi, prev_oi, close, kind):
        market = {
            "ltp": ltp, "volume": 250_000, "oi": oi,
            "close_price": ltp if close is None else close,
            "bid_price": round(ltp * 0.998, 2), "bid_qty": 1500,
            "ask_price": round(ltp * 1.002, 2), "ask_qty": 1500,
            "prev_oi": oi if prev_oi is None else prev_oi,
        }
        payload = {"instrument_key": f"NSE_FO|{kind}{int(strike)}", "market_data": market}
        if greeks:
            payload["option_greeks"] = {
                "vega": 5.1, "theta": -7.4, "gamma": 0.0003,
                "delta": 0.5 if kind == "CE" else -0.5, "iv": 13.5, "pop": 42.0,
            }
        return payload

    return {
        "expiry": expiry, "pcr": 1.1, "strike_price": strike,
        "underlying_key": UNDERLYING, "underlying_spot_price": spot,
        "call_options": side(call_ltp, call_oi, call_prev_oi, call_close, "CE"),
        "put_options": side(put_ltp, put_oi, put_prev_oi, put_close, "PE"),
    }


# ------------------------------------------------------- contract discovery

def test_contracts_parse_into_typed_objects():
    parsed = contracts_module.parse_contracts([
        contract_row(24_900, "CE"), contract_row(24_900, "PE")])
    assert len(parsed) == 2
    assert {item.option_type for item in parsed} == {OptionType.CE, OptionType.PE}
    assert parsed[0].lot_size == 75
    assert parsed[0].expiry == "2026-10-01"


def test_unusable_contract_rows_are_dropped():
    rows = [
        contract_row(24_900, "CE"),
        contract_row(24_900, "XX"),                       # not an option
        {**contract_row(24_950, "CE"), "strike_price": 0},
        {**contract_row(25_000, "CE"), "instrument_key": ""},
        {**contract_row(25_050, "CE"), "expiry": "not-a-date"},
        {},
    ]
    assert len(contracts_module.parse_contracts(rows)) == 1


def test_nearest_expiry_is_discovered_never_hard_coded():
    parsed = contracts_module.parse_contracts([
        contract_row(24_900, "CE", expiry="2026-10-08"),
        contract_row(24_900, "CE", expiry="2026-10-01"),
        contract_row(24_900, "CE", expiry="2026-10-29"),
    ])
    assert contracts_module.nearest_expiry(parsed, date(2026, 9, 28)) == "2026-10-01"


def test_expiry_day_itself_still_counts_as_tradeable():
    """Contracts trade until the close on expiry day."""
    parsed = contracts_module.parse_contracts([
        contract_row(24_900, "CE", expiry="2026-10-01"),
        contract_row(24_900, "CE", expiry="2026-10-08"),
    ])
    assert contracts_module.nearest_expiry(parsed, date(2026, 10, 1)) == "2026-10-01"


def test_expired_contracts_are_skipped():
    parsed = contracts_module.parse_contracts([
        contract_row(24_900, "CE", expiry="2026-09-24"),
        contract_row(24_900, "CE", expiry="2026-10-08"),
    ])
    assert contracts_module.nearest_expiry(parsed, date(2026, 9, 28)) == "2026-10-08"


def test_no_unexpired_contracts_yields_none():
    parsed = contracts_module.parse_contracts([contract_row(24_900, "CE", expiry="2026-01-01")])
    assert contracts_module.nearest_expiry(parsed, date(2026, 9, 28)) is None


# --------------------------------------------------------- strikes and ladder

@pytest.mark.parametrize("spot,expected", [
    (24_900.0, 24_900.0), (24_924.0, 24_900.0), (24_926.0, 24_950.0),
    (24_925.0, 24_950.0), (24_874.9, 24_850.0),
])
def test_atm_strike_snaps_to_the_ladder(spot, expected):
    assert contracts_module.atm_strike(spot, 50) == pytest.approx(expected)


def test_atm_strike_rejects_a_non_positive_step():
    with pytest.raises(ValueError):
        contracts_module.atm_strike(24_900.0, 0)


def test_strike_window_is_symmetric_around_atm():
    window = contracts_module.strike_window(24_912.0, 50, 2)
    assert window == [24_800.0, 24_850.0, 24_900.0, 24_950.0, 25_000.0]


def test_strike_step_is_inferred_from_listed_contracts():
    """Guards against a stale STRIKE_STEP silently misplacing every ATM."""
    parsed = contracts_module.parse_contracts(
        [contract_row(24_000 + index * 100, "CE") for index in range(8)])
    assert contracts_module.infer_strike_step(parsed, fallback=50) == 100


def test_strike_step_falls_back_when_too_few_contracts():
    parsed = contracts_module.parse_contracts([contract_row(24_900, "CE")])
    assert contracts_module.infer_strike_step(parsed, fallback=50) == 50


def test_lot_size_is_taken_from_the_broker():
    parsed = contracts_module.parse_contracts([contract_row(24_900, "CE")])
    assert contracts_module.infer_lot_size(parsed, fallback=25) == 75


# -------------------------------------------------------------- chain parsing

def test_chain_parses_both_legs_with_greeks():
    chain = option_chain.parse_chain(
        [chain_row(24_900, 120.0, 110.0, 1_000_000, 900_000)],
        UNDERLYING, "2026-10-01", ist(11, 35))
    assert len(chain.strikes) == 1
    row = chain.strikes[0]
    assert row.call is not None and row.put is not None
    assert row.call.last_price == pytest.approx(120.0)
    assert row.call.implied_volatility == pytest.approx(13.5)
    assert row.put.delta == pytest.approx(-0.5)
    assert chain.spot == pytest.approx(24_900.0)
    assert chain.fetched_at == ist(11, 35)


def test_missing_greeks_stay_none_and_are_not_fabricated():
    chain = option_chain.parse_chain(
        [chain_row(24_900, 120.0, 110.0, 1_000_000, 900_000, greeks=False)],
        UNDERLYING, "2026-10-01")
    leg = chain.strikes[0].call
    assert leg is not None
    assert leg.implied_volatility is None
    assert leg.delta is None and leg.theta is None


def test_absent_market_fields_are_none_not_zero():
    row = chain_row(24_900, 120.0, 110.0, 1_000_000, 900_000)
    del row["call_options"]["market_data"]["oi"]
    del row["call_options"]["market_data"]["bid_price"]
    leg = option_chain.parse_chain([row], UNDERLYING, "2026-10-01").strikes[0].call
    assert leg is not None
    assert leg.open_interest is None
    assert leg.bid_price is None
    assert leg.oi_change is None


def test_chain_rows_without_a_strike_are_dropped():
    rows = [chain_row(24_900, 120.0, 110.0, 1_000, 1_000), {"expiry": "2026-10-01"}]
    assert len(option_chain.parse_chain(rows, UNDERLYING, "2026-10-01").strikes) == 1


def test_chain_strikes_are_sorted():
    rows = [chain_row(strike, 100.0, 100.0, 1_000, 1_000)
            for strike in (25_000, 24_800, 24_900)]
    chain = option_chain.parse_chain(rows, UNDERLYING, "2026-10-01")
    assert list(chain.strike_prices) == [24_800.0, 24_900.0, 25_000.0]


def test_window_restriction_keeps_only_monitored_strikes():
    rows = [chain_row(24_700 + index * 50, 100.0, 100.0, 1_000, 1_000)
            for index in range(10)]
    chain = option_chain.parse_chain(rows, UNDERLYING, "2026-10-01")
    trimmed = option_chain.restrict_to_window(chain, [24_850.0, 24_900.0, 24_950.0])
    assert list(trimmed.strike_prices) == [24_850.0, 24_900.0, 24_950.0]


# -------------------------------------------------------- leg computed fields

def test_oi_change_and_spread_are_derived_correctly():
    leg = OptionLeg(instrument_key="K", option_type=OptionType.CE, last_price=100.0,
                    close_price=90.0, open_interest=1_100.0, previous_open_interest=1_000.0,
                    bid_price=99.0, ask_price=101.0)
    assert leg.oi_change == pytest.approx(100.0)
    assert leg.oi_change_percent == pytest.approx(10.0)
    assert leg.price_change == pytest.approx(10.0)
    assert leg.spread == pytest.approx(2.0)
    assert leg.mid_price == pytest.approx(100.0)
    assert leg.spread_percent == pytest.approx(2.0)


def test_crossed_or_missing_quotes_produce_no_spread():
    crossed = OptionLeg(instrument_key="K", option_type=OptionType.CE,
                        bid_price=101.0, ask_price=99.0)
    assert crossed.spread is None and crossed.spread_percent is None
    assert OptionLeg(instrument_key="K", option_type=OptionType.CE).spread is None


def test_liquidity_gate_reports_every_reason_for_rejection():
    thin = OptionLeg(instrument_key="K", option_type=OptionType.CE, last_price=5.0,
                     open_interest=100.0, volume=10, bid_price=4.0, ask_price=6.0)
    ok, problems = thin.is_tradeable(min_oi=50_000, min_volume=1_000,
                                     max_spread_percent=1.5)
    assert ok is False
    assert len(problems) == 3
    assert any("OI" in item for item in problems)
    assert any("volume" in item for item in problems)
    assert any("spread" in item for item in problems)


def test_liquidity_gate_passes_a_healthy_leg():
    good = OptionLeg(instrument_key="K", option_type=OptionType.CE, last_price=120.0,
                     open_interest=1_000_000.0, volume=500_000,
                     bid_price=119.9, ask_price=120.1)
    ok, problems = good.is_tradeable(50_000, 1_000, 1.5)
    assert ok is True and problems == []


def test_unavailable_fields_block_tradeability_rather_than_being_assumed():
    unknown = OptionLeg(instrument_key="K", option_type=OptionType.CE, last_price=120.0)
    ok, problems = unknown.is_tradeable(50_000, 1_000, 1.5)
    assert ok is False
    assert any("unavailable" in item for item in problems)


# ------------------------------------------------------- OI interpretation rules

@pytest.mark.parametrize("price_change,oi_change,expected", [
    (10.0, 200_000, OIInterpretation.LONG_BUILDUP),
    (-10.0, 200_000, OIInterpretation.SHORT_BUILDUP),
    (10.0, -200_000, OIInterpretation.SHORT_COVERING),
    (-10.0, -200_000, OIInterpretation.LONG_UNWINDING),
])
def test_the_four_price_oi_combinations(price_change, oi_change, expected):
    base_oi = 1_000_000.0
    leg = OptionLeg(instrument_key="K", option_type=OptionType.CE,
                    last_price=100.0 + price_change, close_price=100.0,
                    open_interest=base_oi + oi_change,
                    previous_open_interest=base_oi)
    assert option_metrics.interpret_leg(leg) is expected


def test_small_oi_changes_are_treated_as_noise():
    leg = OptionLeg(instrument_key="K", option_type=OptionType.CE, last_price=110.0,
                    close_price=100.0, open_interest=1_000_100.0,
                    previous_open_interest=1_000_000.0)
    assert option_metrics.interpret_leg(leg) is OIInterpretation.INCONCLUSIVE


def test_interpretation_is_inconclusive_without_data():
    assert option_metrics.interpret_leg(None) is OIInterpretation.INCONCLUSIVE
    bare = OptionLeg(instrument_key="K", option_type=OptionType.CE, last_price=100.0)
    assert option_metrics.interpret_leg(bare) is OIInterpretation.INCONCLUSIVE


# ---------------------------------------------------------------- chain metrics

def build_chain(rows, spot=24_900.0):
    return option_chain.parse_chain(rows, UNDERLYING, "2026-10-01")


def test_pcr_and_totals_are_computed():
    rows = [chain_row(24_900, 120.0, 110.0, 1_000_000, 1_500_000)]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.total_call_oi == pytest.approx(1_000_000)
    assert metrics.total_put_oi == pytest.approx(1_500_000)
    assert metrics.pcr_oi == pytest.approx(1.5)


def test_pcr_alone_never_produces_a_direction():
    """Stated requirement: PCR is not directional truth on its own."""
    rows = [chain_row(24_900, 120.0, 110.0, 1_000_000, 5_000_000)]  # PCR 5.0, no OI change
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.pcr_oi == pytest.approx(5.0)
    assert metrics.bias == "NEUTRAL"


def test_change_in_oi_pcr_is_withheld_when_calls_shed_oi():
    rows = [chain_row(24_900, 120.0, 110.0, 900_000, 1_100_000,
                      call_prev_oi=1_000_000, put_prev_oi=1_000_000)]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.total_call_oi_change == pytest.approx(-100_000)
    assert metrics.pcr_oi_change is None


def test_largest_oi_and_oi_addition_strikes_are_identified():
    rows = [
        chain_row(24_800, 200.0, 40.0, 500_000, 3_000_000, put_prev_oi=1_000_000),
        chain_row(24_900, 120.0, 110.0, 800_000, 900_000),
        chain_row(25_000, 60.0, 200.0, 4_000_000, 400_000, call_prev_oi=1_000_000),
    ]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.max_call_oi_strike == pytest.approx(25_000.0)
    assert metrics.max_put_oi_strike == pytest.approx(24_800.0)
    assert metrics.max_call_oi_addition_strike == pytest.approx(25_000.0)
    assert metrics.max_put_oi_addition_strike == pytest.approx(24_800.0)


def test_call_resistance_is_above_spot_and_put_support_below():
    rows = [
        chain_row(24_800, 200.0, 40.0, 200_000, 4_000_000),
        chain_row(24_900, 120.0, 110.0, 300_000, 500_000),
        chain_row(25_000, 60.0, 200.0, 4_000_000, 300_000),
    ]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.call_resistance == pytest.approx(25_000.0)
    assert metrics.put_support == pytest.approx(24_800.0)


def test_a_thin_evenly_spread_chain_names_no_wall():
    rows = [chain_row(24_700 + index * 50, 100.0, 100.0, 500_000, 500_000)
            for index in range(20)]
    metrics = option_metrics.compute(build_chain(rows), 25_100.0, Settings())
    assert metrics.call_resistance is None
    assert metrics.put_support is None


def test_unwinding_strikes_are_listed():
    rows = [
        chain_row(24_800, 200.0, 40.0, 500_000, 500_000, put_prev_oi=1_000_000),
        chain_row(25_000, 60.0, 200.0, 400_000, 500_000, call_prev_oi=1_000_000),
    ]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert 24_800.0 in metrics.put_unwinding_strikes
    assert 25_000.0 in metrics.call_unwinding_strikes


def test_atm_straddle_and_iv_are_reported():
    rows = [chain_row(24_900, 120.0, 110.0, 1_000_000, 1_000_000)]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.atm_strike == pytest.approx(24_900.0)
    assert metrics.atm_straddle == pytest.approx(230.0)
    assert metrics.atm_iv == pytest.approx(13.5)


def test_metrics_degrade_gracefully_without_a_chain():
    metrics = option_metrics.compute(None, 24_900.0, Settings())
    assert metrics.atm_strike is None
    assert metrics.pcr_oi is None
    assert metrics.bias == "NEUTRAL"
    assert "unavailable" in metrics.bias_reasons[0]


def test_metrics_degrade_gracefully_without_a_spot():
    rows = [chain_row(24_900, 120.0, 110.0, 1_000_000, 1_000_000)]
    assert option_metrics.compute(build_chain(rows), None, Settings()).atm_strike is None


def test_atm_falls_back_to_the_closest_listed_strike():
    settings = Settings(instruments=InstrumentConfig(strike_step=50))
    rows = [chain_row(24_800, 200.0, 40.0, 1_000, 1_000),
            chain_row(25_000, 60.0, 200.0, 1_000, 1_000)]
    metrics = option_metrics.compute(build_chain(rows), 24_910.0, settings)
    assert metrics.atm_strike in (24_800.0, 25_000.0)


# ------------------------------------------------------------- directional bias

def test_put_writing_below_spot_reads_bullish():
    rows = [chain_row(24_850, 150.0, 90.0, 1_000_000, 2_500_000,
                      put_prev_oi=1_000_000, put_close=110.0)]
    metrics = option_metrics.compute(build_chain(rows), 24_850.0, Settings())
    assert metrics.put_oi_interpretation is OIInterpretation.SHORT_BUILDUP
    assert metrics.bias == "BULLISH"
    assert any("writing" in reason for reason in metrics.bias_reasons)


def test_call_writing_above_spot_reads_bearish():
    rows = [chain_row(24_950, 90.0, 150.0, 2_500_000, 1_000_000,
                      call_prev_oi=1_000_000, call_close=110.0)]
    metrics = option_metrics.compute(build_chain(rows), 24_950.0, Settings())
    assert metrics.call_oi_interpretation is OIInterpretation.SHORT_BUILDUP
    assert metrics.bias == "BEARISH"


def test_bias_is_neutral_when_both_sides_add_equally():
    rows = [chain_row(24_900, 110.0, 110.0, 2_000_000, 2_000_000,
                      call_prev_oi=1_000_000, put_prev_oi=1_000_000,
                      call_close=120.0, put_close=120.0)]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.bias == "NEUTRAL"


def test_bias_always_records_its_reasons():
    rows = [chain_row(24_900, 120.0, 110.0, 1_000_000, 1_000_000)]
    metrics = option_metrics.compute(build_chain(rows), 24_900.0, Settings())
    assert metrics.bias_reasons


# ----------------------------------------------------------- registry behaviour

class FakeClient:
    def __init__(self, rows, fail=False):
        self.rows = rows
        self.fail = fail
        self.calls = 0

    def option_contracts(self, instrument_key, expiry_date=None):
        self.calls += 1
        if self.fail:
            raise BrokerDataError("boom")
        return self.rows


def test_registry_discovers_expiry_step_and_lot_size():
    rows = [contract_row(24_800 + index * 50, side, expiry="2026-10-01")
            for index in range(6) for side in ("CE", "PE")]
    rows += [contract_row(24_900, "CE", expiry="2026-10-08")]
    registry = contracts_module.ContractRegistry(Settings(), FakeClient(rows))
    assert registry.refresh(date(2026, 9, 28)) == "2026-10-01"
    assert registry.strike_step == 50
    assert registry.lot_size == 75
    assert all(item.expiry == "2026-10-01" for item in registry.contracts)


def test_registry_honours_an_explicit_expiry_override():
    settings = Settings(instruments=InstrumentConfig(expiry_override="2026-10-08"))
    rows = [contract_row(24_900, "CE", expiry="2026-10-01"),
            contract_row(24_900, "CE", expiry="2026-10-08")]
    registry = contracts_module.ContractRegistry(settings, FakeClient(rows))
    assert registry.refresh(date(2026, 9, 28)) == "2026-10-08"


def test_registry_skips_same_day_expiry_by_default():
    """On expiry day a long option is mostly time decay; use next week's."""
    rows = [contract_row(24_900, "CE", expiry="2026-10-01"),
            contract_row(24_900, "CE", expiry="2026-10-08")]
    registry = contracts_module.ContractRegistry(Settings(), FakeClient(rows))
    assert registry.refresh(date(2026, 10, 1)) == "2026-10-08"
    assert registry.refresh(date(2026, 9, 30)) == "2026-10-01"


def test_registry_allows_expiry_day_when_configured():
    settings = Settings(instruments=InstrumentConfig(min_days_to_expiry=0))
    rows = [contract_row(24_900, "CE", expiry="2026-10-01"),
            contract_row(24_900, "CE", expiry="2026-10-08")]
    registry = contracts_module.ContractRegistry(settings, FakeClient(rows))
    assert registry.refresh(date(2026, 10, 1)) == "2026-10-01"


def test_registry_falls_back_to_expiry_day_when_nothing_later_is_listed():
    rows = [contract_row(24_900, "CE", expiry="2026-10-01")]
    registry = contracts_module.ContractRegistry(Settings(), FakeClient(rows))
    assert registry.refresh(date(2026, 10, 1)) == "2026-10-01"


def test_nearest_expiry_respects_a_minimum_distance():
    parsed = contracts_module.parse_contracts([
        contract_row(24_900, "CE", expiry="2026-10-01"),
        contract_row(24_900, "CE", expiry="2026-10-08"),
    ])
    assert contracts_module.nearest_expiry(parsed, date(2026, 9, 30), 1) == "2026-10-01"
    assert contracts_module.nearest_expiry(parsed, date(2026, 9, 30), 2) == "2026-10-08"


def test_registry_rejects_an_override_that_is_not_listed():
    settings = Settings(instruments=InstrumentConfig(expiry_override="2027-01-01"))
    registry = contracts_module.ContractRegistry(
        settings, FakeClient([contract_row(24_900, "CE")]))
    with pytest.raises(BrokerDataError, match="OPTION_EXPIRY_OVERRIDE"):
        registry.refresh(date(2026, 9, 28))


def test_registry_reports_an_empty_contract_list():
    registry = contracts_module.ContractRegistry(Settings(), FakeClient([]))
    with pytest.raises(BrokerDataError, match="No option contracts"):
        registry.refresh(date(2026, 9, 28))


def test_registry_finds_legs_and_builds_subscription_keys():
    rows = [contract_row(24_800 + index * 50, side, expiry="2026-10-01")
            for index in range(6) for side in ("CE", "PE")]
    settings = Settings(instruments=InstrumentConfig(atm_strikes_each_side=1))
    registry = contracts_module.ContractRegistry(settings, FakeClient(rows))
    registry.refresh(date(2026, 9, 28))
    assert registry.find(24_900.0, OptionType.CE) is not None
    assert registry.find(99_999.0, OptionType.CE) is None
    keys = registry.keys_for_window(24_900.0)
    assert len(keys) == 6           # 3 strikes x 2 sides
    assert len(set(keys)) == 6
