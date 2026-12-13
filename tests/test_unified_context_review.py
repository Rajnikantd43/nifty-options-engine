from datetime import datetime,timedelta
from research.unified_context_review import review,asof,context,metrics


def test_price_policy_and_unknown_flow_do_not_read_outcomes():
    s={'spot':'120','ema_fast':'115','ema_mid':'110','rsi':'60','macd_histogram':'1',
       'feed_state':'CONNECTED','system_health':'HEALTHY','regime':'TRENDING_UP','structure':'BREAKOUT_UP'}
    assert review(s,'CALL')['flow_keep']
    assert not review(s,'PUT')['price_keep']
    flow={'max_gap_s':'1','spread_med':'2','delta_ratio':'-.3'}
    assert review(s,'CALL',flow)['price_keep'] and not review(s,'CALL',flow)['flow_keep']
    flow['max_gap_s']='20'
    assert review(s,'CALL',flow)['flow_keep']
    s['system_health']='UNHEALTHY'
    assert not review(s,'CALL')['price_keep']
    assert not review(None,'CALL')['price_keep']


def test_asof_rejects_future_and_stale_snapshots():
    at=datetime.fromisoformat('2026-10-28T10:00:02+05:30')
    r=[{'timestamp':(at+timedelta(seconds=s)).isoformat()} for s in (-31,1)]
    assert asof(r,at) is None
    r.append({'timestamp':(at-timedelta(seconds=2)).isoformat()})
    assert asof(r,at)==r[-1]


def test_future_news_not_admitted_and_missing_is_unknown():
    at=datetime.fromisoformat('2026-10-28T10:00:02+05:30')
    a={'published_at':at.isoformat(),'observed_at':(at+timedelta(seconds=1)).isoformat()}
    doc={'inputs':{'news_context':{'status':'AVAILABLE','articles':[a]}}}
    assert context(doc,at)['eligible_articles']==0
    assert context(None,at)['news_status']=='UNKNOWN'


def test_rejection_reports_both_missed_wins_and_avoided_losses():
    rs=[{'net':100,'keep':False},{'net':-200,'keep':False},{'net':30,'keep':True}]
    r=metrics(rs,'keep')
    assert r['net']==30 and r['missed_winning_pnl']==100 and r['avoided_loss']==200
