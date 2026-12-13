"""Adversarial audit reproducers. Strict xfails are OPEN findings, not approvals.

Owner-controlled implementations are deliberately unchanged. Remove an xfail only
when its named issue is corrected and the intended invariant passes.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from app.utils.time_utils import IST


def at(h=10, m=30):
    return datetime(2026, 1, 5, h, m, tzinfo=IST)


def series():
    return [((at(9, 15)+timedelta(minutes=5*i)).isoformat(), 100+i, 102+i, 99+i, 101+i)
            for i in range(75)]


@pytest.mark.xfail(strict=True, reason="A03: VX1 row offsets stretch clock horizons across missing bars")
def test_vx1_requires_exact_sixty_minute_path():
    from research.regime_study import vx1_rows
    bars = [b for b in series() if b[0][11:16] != "10:45"]
    vix = {"2026-01-05": [(b[0], 14, 14, 14, 14) for b in bars]}
    rows, _ = vx1_rows([NS(date="2026-01-05", bars=bars)], vix)
    assert not any(r["clock"] == "10:15" for r in rows)


@pytest.mark.xfail(strict=True, reason="A04: desk as_of compares start rather than close")
def test_desk_excludes_bar_starting_at_as_of(monkeypatch):
    from scripts import claude_structure as cs
    b = cs.Bar(at().replace(tzinfo=None), 100, 110, 90, 105)
    monkeypatch.setattr(cs, "load_5m", lambda *args: [b])
    assert cs.analyse("2026-01-05", "10:30").get("status") == "no bars today yet"


@pytest.mark.xfail(strict=True, reason="A04: desk resampler emits incomplete higher-timeframe bucket")
def test_desk_resampler_rejects_missing_constituent():
    from scripts import claude_structure as cs
    bars = [cs.Bar(at(9, m).replace(tzinfo=None), 100, 101, 99, 100) for m in (15, 25)]
    assert cs.resample(bars, 15) == []


@pytest.mark.xfail(strict=True, reason="A05: set equality hides duplicate MTF constituents")
def test_research_mtf_rejects_conflicting_duplicate():
    from research.decision.mtf import closed_bars
    bars = [(at(9, m), 100, 101, 99, 100) for m in (15, 20, 25)]
    bars.append((at(9, 20), 100, 1000, 99, 100))
    result, _ = closed_bars(bars, at(9, 30), 15)
    assert result == []


@pytest.mark.xfail(strict=True, reason="A06: snapshot guard trusts interval and closed flag")
def test_snapshot_rejects_invalid_interval_and_forming_flag():
    from research.decision.snapshot import check_no_lookahead, LookAheadError
    from app.market_data.models import Candle
    c = Candle(instrument_key="NSE_INDEX|Nifty 50", start=at()+timedelta(minutes=4),
               interval_minutes=-5, open=100, high=101, low=99, close=100, closed=False)
    with pytest.raises(LookAheadError):
        check_no_lookahead(NS(now=at(), closed_candles=[c], option_chain=None))


@pytest.mark.xfail(strict=True, reason="A07: infinite quote is EXECUTABLE")
def test_quote_rejects_infinite_ask():
    from research.decision.option_execution import check_quote, EXECUTABLE
    from tests.test_decision import leg
    assert check_quote(leg(ask=float("inf")), at(), at(), 180, 2).status != EXECUTABLE


@pytest.mark.xfail(strict=True, reason="A07: NaN delta produces an OK NaN hurdle")
def test_hurdle_rejects_nonfinite_greek():
    from research.decision.option_execution import check_quote, buy_hurdle
    from tests.test_decision import leg
    q = check_quote(leg(delta=float("nan")), at(), at(), 180, 2)
    assert buy_hurdle(q, 65, 30, NS(risk=NS(charges_enabled=False))).status == "UNKNOWN"


@pytest.mark.xfail(strict=True, reason="A08: quote study admits after-hours and has no age test")
def test_quote_study_excludes_after_hours(monkeypatch):
    from research.decision import quote_study as qs
    row = {"spot": "22500", "strike": "22500", "timestamp": "2026-10-16T17:45:00+05:30"}
    for side, delta in (("ce", ".5"), ("pe", "-.5")):
        row.update({side+"_"+k: v for k, v in dict(bid="100", ask="100.2", ltp="100.1", delta=delta, theta="-15").items()})
    monkeypatch.setattr(qs, "rows", lambda _: [("2026-10-16", row)])
    _, _, spreads, _ = qs.study(None, NS(risk=NS(charges_enabled=False)))
    assert not spreads


@pytest.mark.xfail(strict=True, reason="A09: F3 boundary gap is absent from max_gap_s")
def test_orderflow_flags_inter_bucket_gap(monkeypatch):
    from research import orderflow_bars as ob
    times = [at(9, 19).replace(second=58), at(9, 19).replace(second=59), at(9, 25), at(9, 25).replace(second=1)]
    frames = [dict(t=t, vtt=100+100*i, ltp=100+i, oi=100, depth=[[1, 99, 1, 101]]) for i,t in enumerate(times)]
    monkeypatch.setattr(ob, "frames", lambda *args: frames)
    result = ob.bars("2026-01-05")
    assert result[-1]["max_gap_s"] >= 301


def test_resume_waits_for_connectivity_even_when_poll_overdue():
    from intel.collector import Collector, RESUME_GRACE
    c = Collector.__new__(Collector)
    c.sources = [NS(name="news", network=True)]
    c.failures, c.stats = {"news": 3}, {}
    c.next_due = {"news": at()-timedelta(hours=1)}
    c._run_log = lambda _: None
    c.on_resume(at(), 3600)
    assert c.next_due["news"] >= at()+RESUME_GRACE


def test_engine_monitor_rejects_future_status():
    from app.reports.early_alerts import engine_health_check
    status = dict(timestamp=(at()+timedelta(hours=1)).isoformat(), running=True,
                  ai_enabled=False, storage_healthy=True)
    streak = {}
    engine_health_check(status, at(), streak)
    assert engine_health_check(status, at()+timedelta(seconds=20), streak)


@pytest.mark.xfail(strict=True, reason="A14: ER1 primary input CSV absent from data fingerprint")
def test_manifest_changes_when_er1_trade_input_changes(tmp_path, monkeypatch):
    from research import manifest as mf
    monkeypatch.setattr(mf, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(mf, "source_hashes", lambda: {})
    p = tmp_path / "backtests/baseline_20261013.csv"
    p.parent.mkdir()
    p.write_text("net\n-100\n")
    mf.data_hash.cache_clear()
    before = mf.fingerprint("regime_study_vx1_er1", "ER1")
    p.write_text("net\n100\n")
    mf.data_hash.cache_clear()
    after = mf.fingerprint("regime_study_vx1_er1", "ER1")
    mf.data_hash.cache_clear()
    assert before != after


@pytest.mark.xfail(strict=True, reason="A15: scorer does not validate claimed horizon")
def test_forecast_score_requires_target_to_match_horizon():
    from research.forecast_scorecard import score
    target = at()+timedelta(minutes=5)
    doc = dict(issued_at=at().isoformat(), recorded_at=at().isoformat(),
               prediction={"forecasts": [dict(target_time=target.isoformat(), horizon_minutes=60,
                   lower=90, upper=110, point_forecast=100)]})
    assert score(doc, {target: [100]}, target)[0]["status"] != "SCORED"


def test_index_average_is_not_futures_volume_weighted_price():
    from app.indicators.technical import vwap
    index = [NS(typical_price=100, volume=0), NS(typical_price=110, volume=0)]
    futures = [NS(typical_price=100, volume=1), NS(typical_price=110, volume=9)]
    assert vwap(index).value == 105 and not vwap(index).volume_weighted
    assert vwap(futures).value == 109 and vwap(futures).volume_weighted


def test_independent_efficiency_ignores_current_forming_bar():
    from research.independent_weekend_audit import efficiency
    b = series()
    first = efficiency(b, at(9, 30).isoformat(), 1)
    b[3] = (b[3][0], 100, 9999, 99, 9999)
    assert efficiency(b, at(9, 30).isoformat(), 1) == first


def test_pe_moneyness_and_spread_floor():
    from research.decision.option_execution import modeled_backtest_spread
    from research.option_sim import half
    assert ((22600-22500)//50)*-1 == -2  # PE above ATM is ITM, correctly signed
    for premium in (1, 10, 100, 1000):
        assert modeled_backtest_spread(premium) == 2*half(premium)
    assert .48*half(1) == .024  # sensitivity must scale the floor too


@pytest.mark.xfail(strict=True, reason="A04: forming FVG is drawn at index zero when its anchor is absent")
def test_desk_overlay_does_not_backdate_forming_fvg(monkeypatch):
    import sys
    from scripts import claude_structure as cs
    from scripts import claude_chart_snapshot as chart
    monkeypatch.setitem(sys.modules, "claude_structure", cs)
    bb = [cs.Bar(at(10, m).replace(tzinfo=None), *ohlc) for m, ohlc in (
        (20, (100, 101, 99, 100)), (25, (101, 110, 100, 109)), (30, (109, 112, 108, 111)))]
    monkeypatch.setattr(cs, "load_5m", lambda _: bb)
    monkeypatch.setattr(cs, "supply_demand", lambda *args: [])
    monkeypatch.setattr(cs, "swings", lambda *args, **kwargs: [])
    patches = []
    ax = NS(add_patch=patches.append, axhline=lambda *a, **k: None, text=lambda *a, **k: None)
    chart.draw_structure(ax, "2026-01-05", "10:30", [("10:20", 100, 101, 99, 100), ("10:25", 101, 110, 100, 109)])
    assert patches == []


@pytest.mark.xfail(strict=True, reason="A15: crash between forecast and cycle commits permits divergent restart prediction")
def test_restart_recovers_the_committed_prediction(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from app.analysis import shadow_agents as sa
    from tests.test_shadow_agents import fixture
    task, settings, now = fixture(tmp_path)
    saved_writer = sa.write_status
    def crash(path, document):
        if Path(path).name.startswith("cycle-"):
            raise OSError("simulated crash after immutable forecast commit")
        return saved_writer(path, document)
    monkeypatch.setattr(sa, "write_status", crash)
    with pytest.raises(OSError):
        sa.ShadowMaster(settings, clock=lambda: now).process(task)
    forecast = next(tmp_path.rglob("forecast-*.json"))
    committed = json.loads(forecast.read_text())["prediction"]
    assert committed["status"] == "AVAILABLE"
    monkeypatch.setattr(sa, "write_status", saved_writer)
    restarted = sa.ShadowMaster(settings, clock=lambda: now+timedelta(minutes=5))
    restarted.debate.run = lambda *a, **k: {"status": "DISABLED"}
    restarted.challenge = lambda *a, **k: {"status": "DISABLED"}
    restarted._notify_agent_alerts = lambda *a, **k: None
    restarted.process(task)
    cycle = next(tmp_path.rglob("cycle-*.json"))
    assert json.loads(cycle.read_text())["prediction"] == committed


@pytest.mark.xfail(strict=True, reason="A19: F2 carries old-contract value area into the new futures contract")
def test_f2_roll_does_not_reuse_old_contract_price_levels(monkeypatch):
    from research import feature_study_f2 as f2
    days = {}
    for offset, contract, price in ((0, "2026-01-27", 100), (1, "2026-02-24", 200)):
        start = at(9, 15)+timedelta(days=offset)
        days[start.date()] = [dict(t=start+timedelta(minutes=5*i), o=price, h=price+1,
            l=price-1, c=price, v=100, oi=100, contract=contract) for i in range(75)]
    monkeypatch.setattr(f2, "load_series", lambda: days)
    consumed = []
    def value_area(bb):
        consumed.append(bb[0]["contract"])
        return 99, 101
    monkeypatch.setattr(f2, "value_area", value_area)
    f2.build()
    assert consumed == []
