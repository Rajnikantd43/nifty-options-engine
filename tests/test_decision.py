"""Research decision package: closed multi-timeframe bars, executable quotes, proposal contract."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.market_data.models import OptionLeg, OptionType
from research.decision import mtf
from research.decision.option_execution import EXECUTABLE, buy_hurdle, check_quote, modeled_backtest_spread
from research.decision.proposal import DecisionProposal, EvidenceStatus, Levels, Signal
from research.decision.snapshot import LookAheadError, check_no_lookahead
from tests.conftest import ist

ROOT = Path(__file__).resolve().parents[1]


def bars5(first, n, start_price=100.0):
    return [(first + timedelta(minutes=5 * i), start_price + i, start_price + i + 2, start_price + i - 1,
             start_price + i + 1) for i in range(n)]


# ------------------------------------------------------------------ multi-timeframe
def test_higher_timeframe_bar_only_after_it_closes():
    rows = bars5(ist(9, 15), 6)                                   # 09:15 .. 09:40 starts
    got, excluded = mtf.closed_bars(rows, ist(9, 44), 15)
    assert [b.start for b in got] == [ist(9, 15)]                 # 09:30-09:45 still forming
    assert (got[0].open, got[0].high, got[0].low, got[0].close) == (100.0, 104.0, 99.0, 103.0)
    assert excluded == [(ist(9, 30), "FORMING")]
    got, excluded = mtf.closed_bars(rows, ist(9, 45), 15)
    assert [b.start for b in got] == [ist(9, 15), ist(9, 30)] and excluded == []


def test_a_5m_bar_not_closed_at_as_of_is_ignored_and_gaps_are_not_filled():
    rows = bars5(ist(9, 15), 3)
    got, _ = mtf.closed_bars(rows, ist(9, 29), 15)                # 09:25 bar closes 09:30
    assert got == []
    holed = [r for r in bars5(ist(9, 15), 6) if r[0] != ist(9, 35)]
    got, excluded = mtf.closed_bars(holed, ist(10, 0), 15)
    assert [b.start for b in got] == [ist(9, 15)]
    assert excluded == [(ist(9, 30), "MISSING_CONSTITUENTS 2/3")]


def test_bad_timeframe_and_pre_open_bars_are_rejected():
    with pytest.raises(ValueError):
        mtf.closed_bars([], ist(10, 0), 7)
    with pytest.raises(ValueError):
        mtf.closed_bars([(ist(9, 10), 1, 1, 1, 1)], ist(10, 0), 15)


# ------------------------------------------------------------------ quotes and hurdle
def leg(bid=102.35, ask=102.55, delta=0.5, theta=-15.0):
    return OptionLeg(instrument_key="NSE_FO|1", option_type=OptionType.CE, last_price=102.4,
                     bid_price=bid, ask_price=ask, delta=delta, theta=theta, implied_volatility=11.0)


@pytest.mark.parametrize("item,fetched_offset,status", [
    (None, 0, "NO_QUOTE"),
    (leg(), 30, "FUTURE_QUOTE"),
    (leg(), -400, "STALE"),
    (leg(bid=103.0, ask=102.0), 0, "INVALID"),
    (leg(bid=0.0), 0, "INVALID"),
    (leg(bid=90.0, ask=110.0), 0, "WIDE_SPREAD"),
    (leg(), -10, EXECUTABLE),
])
def test_quote_check_fails_closed(item, fetched_offset, status):
    now = ist(10, 45)
    q = check_quote(item, now + timedelta(seconds=fetched_offset), now, 180, 1.5)
    assert q.status == status


def test_hurdle_is_cost_over_delta_and_unknown_without_greeks():
    settings = SimpleNamespace(risk=SimpleNamespace(charges_enabled=False))
    q = check_quote(leg(), ist(10, 45), ist(10, 45), 180, 1.5)
    h = buy_hurdle(q, 65, 30, settings)
    assert h.status == "OK" and h.charges_per_unit == 0
    assert h.theta_per_unit == pytest.approx(15.0 * 30 / 375)
    assert h.underlying_points == pytest.approx((0.20 + 1.2) / 0.5)
    no_greeks = check_quote(leg(delta=None), ist(10, 45), ist(10, 45), 180, 1.5)
    assert buy_hurdle(no_greeks, 65, 30, settings).status == "UNKNOWN"
    assert modeled_backtest_spread(100.0) == pytest.approx(0.5) and modeled_backtest_spread(10.0) == 0.1


# ------------------------------------------------------------------ proposal contract
BASE = dict(run_id="r", cycle_id="c", forecast_id=None, snapshot_id="s", as_of="2026-10-16T10:45:02+05:30",
            regime="TRENDING_UP", regime_confidence=None, strategy_id="X", strategy_version="1",
            evidence_status=EvidenceStatus.NO_EVIDENCE)
TRADE = dict(instrument_key="NSE_FO|1", expiry="2026-10-19", strike=23100.0, option_type="CE", lot_size=65,
             quote_time="2026-10-16T10:45:02+05:30", bid=102.35, ask=102.55, cost_hurdle_points=4.9,
             underlying=Levels(23100.6, 23071.8, 23149.8), option=Levels(102.55, 88.1, 127.3),
             invalidation=("spot below stop",))


def test_valid_buy_and_no_trade_proposals():
    buy = DecisionProposal(signal=Signal.BUY_CE, **TRADE, **BASE).validate()
    assert len(buy.proposal_id()) == 16 and buy.proposal_id() == buy.proposal_id()
    assert '"signal":"BUY_CE"' in buy.to_json()
    DecisionProposal(signal=Signal.NO_TRADE, reasons=("QUOTE_STALE",), **BASE).validate()


@pytest.mark.parametrize("change,message", [
    (dict(signal=Signal.NO_TRADE, reasons=()), "requires at least one reason"),
    (dict(signal=Signal.NO_TRADE, reasons=("because",)), "unknown reason codes"),
    (dict(signal=Signal.BUY_PE), "option_type CE"),
    (dict(signal=Signal.BUY_CE, underlying=Levels(23100.6, 23149.8, 23071.8)), "underlying"),
    (dict(signal=Signal.BUY_CE, option=Levels(102.55, 130.0, 127.3)), "option levels"),
    (dict(signal=Signal.BUY_CE, option=Levels(102.0, 88.1, 127.3)), "must be the ask"),
    (dict(signal=Signal.BUY_CE, invalidation=()), "invalidation"),
    (dict(signal=Signal.BUY_CE, ask=None), "requires ask"),
])
def test_inconsistent_proposals_are_rejected(change, message):
    fields = dict(signal=Signal.BUY_CE, **TRADE)
    fields.update(change)
    with pytest.raises(ValueError, match=message):
        DecisionProposal(**fields, **BASE).validate()


# ------------------------------------------------------------------ look-ahead
def test_snapshot_with_a_candle_closing_after_as_of_is_rejected():
    candle = SimpleNamespace(start=ist(10, 40), interval_minutes=5)
    ok = SimpleNamespace(now=ist(10, 45), closed_candles=[candle], option_chain=None)
    check_no_lookahead(ok)
    with pytest.raises(LookAheadError):
        check_no_lookahead(SimpleNamespace(now=ist(10, 44), closed_candles=[candle], option_chain=None))
    with pytest.raises(LookAheadError):
        check_no_lookahead(SimpleNamespace(now=ist(10, 45), closed_candles=[candle],
                                           option_chain=SimpleNamespace(fetched_at=ist(10, 46))))


@pytest.mark.skipif(not (ROOT / "data" / "2026-10-16" / "decision_inputs.csv").exists(),
                    reason="recorded session not present")
def test_recorded_session_produces_only_valid_proposals(tmp_path):
    from datetime import date
    from research.decision.propose import run_day
    summary = run_day(date(2026, 10, 16), out_root=tmp_path)
    assert summary["snapshot_errors"] == 0 and summary["proposals"] == 66
    assert summary["reasons"].get("STRATEGY_REJECTED_HISTORICAL") == 2         # the engine's two entries
    assert "BUY_CE" not in summary["reasons"]                                   # evidence gate on by default


# ------------------------------------------------------------------ candidates
def _cand(**kw):
    from research.decision.candidate import Status, StrategyCandidate
    base = dict(strategy_id="C1", version="1", hypothesis="h", regimes=("TRENDING_UP",),
                required_data=(("nifty_5m", 300),), entry_rule="e", exit_rule="x", stop_rule="s",
                target_rule="t", invalidation="i", vehicle="ATM", cost_model="c", risk_limits="r",
                windows={"is": "a"}, exposure=(), status=Status.SHADOW_FORWARD)
    base.update(kw)
    return StrategyCandidate(**base)


def test_candidate_rules_cannot_change_under_the_same_version(tmp_path):
    from research.decision.candidate import Status, register
    path = tmp_path / "reg.jsonl"
    assert register(path, _cand()) is True and register(path, _cand()) is False
    with pytest.raises(ValueError, match="rules differ"):
        register(path, _cand(entry_rule="tuned after seeing results"))
    assert register(path, _cand(status=Status.REJECTED, rejection_reason="failed")) is True   # status trail
    assert register(path, _cand(version="2", entry_rule="tuned after seeing results")) is True
    with pytest.raises(ValueError, match="must say why"):
        _cand(status=Status.REJECTED)


def test_selector_defaults_to_no_trade_and_needs_fresh_applicable_shadow_candidates():
    from research.decision.candidate import BASELINE_ID, Status, select
    fresh = {"nifty_5m": 10}
    assert select([], "TRENDING_UP", fresh)[0] is None
    assert select([_cand(strategy_id=BASELINE_ID)], "TRENDING_UP", fresh)[0] is None
    rejected = _cand(status=Status.REJECTED, rejection_reason="x")
    chosen, reasons = select([rejected], "TRENDING_UP", fresh)
    assert chosen is None and "status REJECTED" in reasons[0]
    assert select([_cand()], "RANGE", fresh)[0] is None                                  # not applicable
    assert select([_cand()], "TRENDING_UP", {"nifty_5m": 900})[0] is None                 # stale input
    assert select([_cand()], "TRENDING_UP", fresh)[0].strategy_id == "C1"
    two = [_cand(), _cand(strategy_id="C2")]
    chosen, reasons = select(two, "TRENDING_UP", fresh)
    assert chosen is None and "no registered rule ranks them" in reasons[-1]


def test_engine_rows_prefer_the_entry_when_a_cycle_journals_exit_and_entry(tmp_path):
    from research.decision.propose import engine_rows
    (tmp_path / "signals.csv").write_text(
        "timestamp,final_decision,candidate\n"
        "2026-10-14T13:50:02+05:30,BUY_PUT_ALERT,PUT_CANDIDATE\n"
        "2026-10-14T13:50:03+05:30,EXIT_ALERT,NO_TRADE\n"
        "2026-10-14T13:55:02+05:30,HOLD,NO_TRADE\n", encoding="utf-8")
    rows = engine_rows(tmp_path)
    assert rows["2026-10-14T13:50"]["final_decision"] == "BUY_PUT_ALERT"
    assert rows["2026-10-14T13:55"]["final_decision"] == "HOLD"
