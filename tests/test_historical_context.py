from datetime import timedelta
from dataclasses import replace
from app.analysis.historical_context import summarize
from tests.conftest import ist


def test_context_excludes_today_future_and_forming_bars(make_candle):
    now = ist(12, 0)
    bar = make_candle(15, 100, 110, 90, 105)
    prior = replace(bar, start=bar.start - timedelta(days=1))
    future = replace(bar, start=bar.start + timedelta(days=1))
    forming = replace(prior, start=prior.start - timedelta(days=1), closed=False)
    result = summarize([bar, prior, future, forming], now)
    assert len(result['sessions']) == 1
    assert result['sessions'][0]['date'] == prior.start.date().isoformat()
    assert result['sessions'][0]['observed_return_percent'] == 5.0


def test_context_is_bounded_and_deduplicates_bars(make_candle):
    now = ist(12, 0)
    bar = make_candle(15, 100, 110, 90, 105)
    bars = [replace(bar, start=bar.start - timedelta(days=n)) for n in range(1, 21)]
    result = summarize(bars + bars, now)
    assert len(result['sessions']) == 10
    assert all(row['observed_bars'] == 1 for row in result['sessions'])


def test_production_ai_payload_contains_prior_session_context(tmp_path):
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    engine, _, _ = make_engine(tmp_path)
    snapshot = engine.build_snapshot(inputs_for(uptrend_candles()))
    context = snapshot.ai_payload()['historical_context']
    assert context['sessions']
    assert all(row['date'] < snapshot.timestamp.date().isoformat() for row in context['sessions'])
