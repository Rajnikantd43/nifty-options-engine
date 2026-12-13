from datetime import datetime, timedelta
from types import SimpleNamespace

from app.config.settings import RiskConfig
from app.market_data.models import Candle
from research.two_session_chart_review import frame, select_quote, simulate, trend


def candle(i, close=100):
    t=datetime.fromisoformat('2026-10-28T09:15:00+05:30')+timedelta(minutes=5*i)
    return Candle('NSE_INDEX|Nifty 50',t,5,close,close+1,close-1,close,closed=True)


def test_quote_never_uses_before_decision_or_late_or_different_expiry():
    t=candle(0).start
    def row(sec,expiry='2026-11-03'):
        return {'timestamp':(t+timedelta(seconds=sec)).isoformat(),'strike':'100','expiry':expiry}
    assert select_quote([row(-1),row(31),row(2)],t,100)['timestamp']==row(2)['timestamp']
    assert select_quote([row(-1),row(31)],t,100) is None
    assert select_quote([row(2)],t,100,'2026-11-10') is None


def test_missing_exit_and_gap_never_manufacture_pnl():
    bars=[candle(i) for i in range(8)]
    s={'at':(bars[0].start+timedelta(minutes=5)).isoformat(),'spot':100,'atr':10}
    settings=SimpleNamespace(risk=RiskConfig())
    assert simulate(s,1,bars,[],settings)['reason']=='NO_ENTRY_SNAPSHOT'
    assert simulate(s,1,bars[:2]+bars[3:],[],settings)['reason']=='CANDLE_GAP'
    assert simulate(s,1,bars[:3],[],settings)['reason']=='NO_COMPLETE_EXIT_PATH'


def test_complete_quotes_pay_ask_receive_bid_and_fees():
    bars=[candle(i) for i in range(8)]
    at=bars[0].start+timedelta(minutes=5)
    s={'at':at.isoformat(),'spot':100,'atr':10}
    def row(t,bid,ask):
        return {'timestamp':(t+timedelta(seconds=2)).isoformat(),'strike':'100','expiry':'2026-11-03',
                'ce_bid':str(bid),'ce_ask':str(ask),'ce_iv':'15','ce_theta':'-10','ce_delta':'.5'}
    qs=[row(at,9,10),row(at+timedelta(minutes=30),12,13)]
    r=simulate(s,1,bars,qs,SimpleNamespace(risk=RiskConfig()))
    assert r['gross']==130 and r['net']<130 and r['stress_net']<r['net']
    assert r['exit_reason']=='TIME_30M'
    qs[-1]['ce_ask']='1'
    assert simulate(s,1,bars,qs,SimpleNamespace(risk=RiskConfig()))['reason']=='INVALID_QUOTE'


def test_prefix_features_do_not_use_future_bars_and_unconfirmed_fib():
    prefix=[candle(i,100+i%5) for i in range(35)]
    before=frame(prefix)
    extended=prefix+[candle(35,10000)]
    assert frame(extended[:35])==before
    assert before['at']==(prefix[-1].start+timedelta(minutes=5)).isoformat()
    assert trend(prefix[:2],15) is None
