"""23 Nov: OI-unwinding evidence uses the nearest strike within 2% of spot (20 Nov cited 20250 at spot 25704)."""
from app.analysis import evidence
from app.config.settings import StrategyConfig
from app.market_data.models import OptionMetrics


def items(spot, calls=(), puts=()):
    collector = evidence._Collector()
    metrics = OptionMetrics(atm_strike=round(spot / 50) * 50, call_unwinding_strikes=tuple(calls),
                            put_unwinding_strikes=tuple(puts))
    evidence._option_chain_evidence(collector, metrics, spot, StrategyConfig())
    return {item.name: item.detail for item in collector.items}


def test_far_put_strike_is_ignored():
    assert "put unwinding" not in items(25704.25, puts=(20250.0,))


def test_nearest_put_strike_below_is_reported():
    got = items(25704.25, puts=(20250.0, 25400.0, 25650.0))
    assert got["put unwinding"].endswith("25650")


def test_nearest_call_strike_above_is_reported_and_far_ignored():
    got = items(25704.25, calls=(25900.0, 25750.0, 30000.0))
    assert got["call unwinding"].endswith("25750")
    assert "call unwinding" not in items(25704.25, calls=(30000.0,))
