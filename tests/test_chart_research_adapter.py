from datetime import datetime, timedelta

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.chart_phase2 import analyze_chart
from research.chart_research_adapter import adapt_phase2_result


START = datetime(2026, 10, 8, 9, 15, tzinfo=IST)
KEY = "NSE_INDEX|Nifty 50"


def test_adapter_emits_stable_readonly_event_provenance():
    rows = []
    for index, close in enumerate([100, 102, 110, 106, 104, 108, 112]):
        rows.append(Candle(KEY, START + timedelta(minutes=5 * index), 5,
                           close, close + 1, close - 1, close, closed=True))
    as_of = rows[-1].start + timedelta(minutes=5)
    source_id = "fixture-candle-prefix"
    phase = analyze_chart(rows, source_data_id=source_id, as_of=as_of)

    first = adapt_phase2_result(phase, source_data_id=source_id, as_of=as_of,
                                instrument=KEY, timeframe="5m")
    second = adapt_phase2_result(phase, source_data_id=source_id, as_of=as_of,
                                 instrument=KEY, timeframe="5m")

    assert first == second
    assert first.snapshot_id and first.feature_fingerprint
    assert first.events
    event = first.events[0]
    assert event.snapshot_id == first.snapshot_id
    assert event.event_id and event.feature_version
    assert event.origin_timestamp <= event.confirmation_timestamp <= event.availability_timestamp
    assert dict(event.evidence_provenance)["source_data_id"] == source_id
    assert not hasattr(event, "order") and not hasattr(event, "decision")
