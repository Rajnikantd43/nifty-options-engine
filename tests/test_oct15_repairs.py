"""Regression cases reproduced by the 15 October readiness review."""
from dataclasses import replace
from datetime import timedelta, timezone

import pytest

from app.analysis.historical_context import summarize
from app.config.settings import Settings, StrategyConfig
from app.execution import dryfire as df
from app.indicators import technical
from app.market_data.models import Candle
from app.positions.charges import BUY, order_charges
from tests.conftest import ist


def bar(hour, minute, price=100, **kw):
    return Candle("K", ist(hour, minute), 5, price, price + 1, price - 1, price, **kw)


def test_session_metrics_exclude_preopen_postclose_and_forming():
    valid = [bar(9, m, 100 + m, closed=True) for m in (15, 20, 25)]
    noise = [bar(9, 5, 999, closed=True), bar(15, 30, 999, closed=True),
             bar(9, 30, 999, closed=False)]
    snap = technical.compute(noise + valid, StrategyConfig())
    assert (snap.day_open, snap.day_high, snap.day_low) == (115, 126, 114)
    assert snap.vwap == 120
    assert (snap.opening_range_high, snap.opening_range_low) == (126, 114)
    prior = [replace(c, start=c.start - timedelta(days=1)) for c in noise + valid]
    assert technical.previous_day_levels(prior, ist(10, 0).date()) == (126, 114, 125)
    context = summarize(prior, ist(10, 0))["sessions"][0]
    assert (context["open"], context["high"], context["close"]) == (115, 126, 125)


@pytest.mark.parametrize("minutes", [(20, 25, 30), (15, 25), (15, 20, 20, 25)])
def test_opening_range_requires_contiguous_unique_bars_from_0915(minutes):
    candles = [bar(9, m, closed=True) for m in minutes]
    assert technical.opening_range(candles, ist(10, 0).date(), 15) == (None, None)


def test_session_selection_converts_utc_and_rejects_bars_crossing_close():
    regular = replace(bar(9, 15, closed=True), start=ist(9, 15).astimezone(timezone.utc))
    assert technical.session_candles([bar(15, 28, closed=True), regular], ist(10, 0).date()) == [regular]


def test_today_vwap_never_falls_back_to_yesterdays_values():
    snap = technical.compute([bar(9, 15, closed=True)], StrategyConfig(),
                             (ist(10, 0) + timedelta(days=1)).date())
    assert snap.vwap is None and not snap.ready and "VWAP" in snap.missing


def test_missing_0915_bar_is_not_relabelled_as_the_session_open():
    snap = technical.compute([bar(9, 20, closed=True)], StrategyConfig())
    assert snap.day_open is None and snap.opening_range_high is None


def test_special_evening_session_is_not_silently_treated_as_normal_hours():
    snap = technical.compute([bar(18, 15, closed=True)], StrategyConfig())
    assert snap.day_open is None and snap.vwap is None and not snap.ready


def preview(**changes):
    now = ist(10, 0)
    row = dict(instrument_key="NSE_FO|TEST", opened_at=now.isoformat(),
               entry_premium=100, stop_premium=100.5, lots=1, entry_spot=22550, target1=22580)
    row.update(changes.pop("row", {}))
    return df.order_plan(row, changes.pop("quote", (now, 99.9, 100, 100)),
                         changes.pop("delta", .5), changes.pop("funds", 100000),
                         Settings(), changes.pop("lot_size", 65), as_of=changes.pop("as_of", now))


def test_preview_cannot_spend_all_cash_on_premium_ignoring_fees():
    result = preview(funds=6565)
    assert result["status"] == "NOT_AFFORDABLE" and not result["orders"]


@pytest.mark.parametrize("stop", [None, "", -1, 0, .01, 102, float("nan"), float("inf")])
def test_preview_requires_valid_protection(stop):
    result = preview(row={"stop_premium": stop})
    assert result["status"] == "INVALID_STOP" and not result["orders"]


@pytest.mark.parametrize("quote", [None, (ist(9, 55), 99, 100, 100),
    (ist(10, 1), 99, 100, 100), (ist(10, 0), 110, 100, 100),
    (ist(10, 0), 0, 100, 100), (ist(10, 0), 99, float("nan"), 100),
    (ist(10, 0), 99, 100, float("inf")), (ist(10, 0), 80, 100, 100)])
def test_preview_refuses_unusable_quotes(quote):
    result = preview(quote=quote)
    assert result["status"] == "INVALID_QUOTE" and not result["orders"]


def test_preview_valid_case_is_capped_protected_and_fee_inclusive():
    result = preview()
    assert result["status"] == "PLANNED" and result["lots"] == 1
    assert [o["purpose"] for o in result["orders"]] == ["ENTRY", "STOP_LOSS", "TARGET"]
    assert result["estimated_cost"] == round(6565 + order_charges(101, 65, BUY, Settings()), 2)
    assert result["estimated_stop_risk"] > (101 - result["stop_limit"]) * 65
    assert result["send_enabled"] is False


def test_preview_does_not_turn_wrong_way_target_into_profit():
    result = preview(delta=-.5)
    assert result["target"] is None and len(result["orders"]) == 2


@pytest.mark.parametrize("lot_size", [0, -1, None, 1.5])
def test_preview_rejects_invalid_contract_size(lot_size):
    assert preview(lot_size=lot_size)["status"] == "INVALID_SIZE"


def test_missing_preview_time_fails_closed():
    result = preview(as_of=None, row={"opened_at": ""})
    assert result["status"] == "INVALID_QUOTE"


def test_paper_position_cash_limit_includes_entry_charges():
    from tests.test_risk import engine, good_contract, technical as tech, structure, levels, SPOT
    from app.risk.risk_engine import build_entry_plan
    from app.market_data.models import Direction
    risk = engine(paper_capital=6500, lot_size=65, max_risk_per_trade_percent=100, max_daily_loss_percent=100)
    plan, _ = build_entry_plan(Direction.CALL, SPOT, tech(), structure(), levels(), risk.settings)
    contract = good_contract(last_price=100, ask_price=100)
    assert risk.size_position(contract, plan)[1] == 0
    risk.state.realised_pnl = 100
    assert risk.size_position(contract, plan)[1] == 1


@pytest.mark.parametrize("change,failed_check", [
    ({"quote": (ist(10, 0), 110, 100, 100)}, "QUOTE_VALID"),
    ({"stop": None}, "PROTECTIVE_STOP"),
    ({"stop": 101}, "PROTECTIVE_STOP"),
])
def test_dryfire_entry_checks_share_preview_validation(change, failed_check):
    from tests.test_dryfire import ctx
    intent = df.Intent("id", ist(10, 0).isoformat(), "p", "ENTRY", "K", "TEST", BUY,
                       "LIMIT", 65, 1, 101, None)
    checks = df.entry_checks(intent, ctx(), change.get("quote", (ist(10, 0), 99, 100, 100)),
                             change.get("stop", 95), Settings())
    assert failed_check in {c["name"] for c in checks if not c["passed"]}


def test_affordable_lots_obeys_total_fee_inclusive_stop_risk():
    from tests.test_dryfire import ctx
    context = ctx(funds=100000)
    settings = Settings()
    lots = df.affordable_lots(context, 101, 100.5, settings)
    _, stop_limit = df.protection_prices(101, 100.5)
    cost, risk = df.entry_cost_and_risk(101, stop_limit, lots * 65, settings)
    assert cost <= context.funds_available and risk <= 1000
    next_cost, next_risk = df.entry_cost_and_risk(101, stop_limit, (lots + 1) * 65, settings)
    assert next_cost > context.funds_available or next_risk > 1000


@pytest.mark.parametrize("failures", [2, 6])
def test_atomic_report_retries_and_preserves_previous_artifact(tmp_path, monkeypatch, failures):
    from research import daily_evidence as evidence
    path = tmp_path / "report.txt"
    path.write_text("previous", encoding="utf-8")
    original = evidence.os.replace
    attempts = []
    def locked(source, destination):
        attempts.append(1)
        if len(attempts) <= failures:
            raise PermissionError("sharing violation")
        original(source, destination)
    monkeypatch.setattr(evidence.os, "replace", locked)
    monkeypatch.setattr(evidence, "sleep", lambda _: None)
    if failures == 6:
        with pytest.raises(PermissionError):
            evidence.atomic_text(path, "new")
        assert path.read_text() == "previous"
    else:
        evidence.atomic_text(path, "new")
        assert path.read_text() == "new"
    assert len(attempts) == min(failures + 1, 6)
    assert not list(tmp_path.glob("*.tmp"))
