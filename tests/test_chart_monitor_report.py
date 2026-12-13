from datetime import datetime, timedelta

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_monitor_report import (
    ResearchCandidateAnnotation,
    build_observation_report,
    render_observation_report,
)
from research.chart_phase2 import analyze_chart
from research.chart_research_adapter import adapt_phase2_result


START = datetime(2026, 10, 8, 9, 15, tzinfo=IST)
KEY = "NSE_INDEX|Nifty 50"


def candles(count=24):
    result = []
    for index in range(count):
        price = 100 + (index * 2 if index < 12 else 24 - (index - 12))
        result.append(Candle(KEY, START + timedelta(minutes=5 * index), 5,
                             price, price + 2, price - 2, price + 1, closed=True))
    return result


def make_snapshot(rows, as_of):
    source_id = "monitor-fixture"
    result = analyze_chart(rows, source_data_id=source_id, as_of=as_of)
    return adapt_phase2_result(result, source_data_id=source_id, as_of=as_of,
                               instrument=KEY, timeframe="5m")


def test_monitor_report_has_observations_mtf_and_no_trade_levels():
    rows = candles()
    as_of = rows[-1].start + timedelta(minutes=5)
    snapshot = make_snapshot(rows, as_of)
    candidate = ResearchCandidateAnnotation("double-top watch", "register-X")

    report = build_observation_report(snapshot, rows, as_of=as_of,
                                      candidates=(candidate,))
    rendered = render_observation_report(report)

    assert len(report.timeframe_context) == 4
    assert report.research_candidates == ("double-top watch [register-X]",)
    assert "Important Levels" in rendered
    assert "Multi-Timeframe Context" in rendered
    assert "entry" not in rendered.lower()
    assert "stop" not in rendered.lower()
    assert "target" not in rendered.lower()


def test_monitor_uses_only_candles_closed_by_asof_and_warns_stale_data():
    rows = candles(8)
    as_of = rows[-2].start + timedelta(minutes=35)
    snapshot = make_snapshot(rows, as_of)

    report = build_observation_report(snapshot, rows, as_of=snapshot.as_of,
                                      stale_after=timedelta(minutes=10))

    assert any(warning.startswith("STALE_CANDLES_") for warning in report.warnings)
    assert report.timeframe_context[0].timeframe == "5m"


def test_monitor_rejects_snapshot_asof_mismatch():
    rows = candles(10)
    as_of = rows[-1].start + timedelta(minutes=5)
    snapshot = make_snapshot(rows, as_of)
    try:
        build_observation_report(snapshot, rows, as_of=as_of + timedelta(minutes=5))
    except ValueError as error:
        assert "as_of" in str(error)
    else:
        raise AssertionError("mismatched as_of was accepted")
