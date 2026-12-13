from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from app.analysis.chart_context import analyze


def bars():
    start = datetime(2026,10,12,9,15,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    return [SimpleNamespace(start=start+timedelta(minutes=5*i), closed=True,
            interval_minutes=5, open=100, high=102, low=98, close=101) for i in range(22)]


def test_future_and_forming_bars_do_not_leak():
    rows=bars()
    now=rows[-2].start+timedelta(minutes=5)
    assert analyze(rows,now)==analyze(rows[:-1],now)
    rows[-1].closed=False
    assert analyze(rows,now)==analyze(rows[:-1],now)


def test_sweep_uses_prior_range_and_flow_is_unavailable():
    rows=bars()
    rows[-1].high=105
    result=analyze(rows,rows[-1].start+timedelta(minutes=5))
    assert result['liquidity_sweeps']==[{'side':'HIGH_REJECTION','level':102}]
    assert result['order_flow']['status']=='UNAVAILABLE'


def test_fvg_does_not_bridge_missing_bars():
    rows=bars()[:3]
    rows[-1].start+=timedelta(minutes=5)
    rows[-1].low=105
    rows[-1].high=110
    rows[-1].close=108
    assert not analyze(rows,rows[-1].start+timedelta(minutes=5))['fvg']
