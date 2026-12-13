"""Read-only historical entry-filter comparison; no live or LLM calls."""
import csv
import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from research.session_learning import finality

ROOT=Path(__file__).resolve().parents[1]
DATA=ROOT/'data'
OUT=ROOT/'research/reports/unified_context_v1_20261030_attempt4'
PROTOCOL=ROOT/'research/protocols/unified_context_v1.json'


def rows(path):
    if not path.exists():return []
    csv.field_size_limit(16*1024*1024)
    with path.open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))


def asof(records,at):
    good=[r for r in records if 0<=(at-datetime.fromisoformat(r['timestamp'])).total_seconds()<=30]
    return max(good,key=lambda r:r['timestamp']) if good else None


def review(snapshot,direction,flow=None):
    if snapshot is None:return {'price_keep':False,'flow_keep':False,'reason':'MISSING_ASOF_SNAPSHOT','flow_status':'UNKNOWN'}
    side=1 if direction=='CALL' else -1
    try:
        x={k:float(snapshot[k]) for k in ('spot','ema_fast','ema_mid','rsi','macd_histogram')}
        if not all(math.isfinite(v) for v in x.values()):raise ValueError()
    except (ValueError,KeyError,TypeError):
        return {'price_keep':False,'flow_keep':False,'reason':'INVALID_FEATURE','flow_status':'UNKNOWN'}
    healthy=snapshot.get('feed_state')=='CONNECTED' and snapshot.get('system_health')=='HEALTHY'
    stack=side*(x['spot']-x['ema_fast'])>0 and side*(x['ema_fast']-x['ema_mid'])>0
    momentum=side*x['macd_histogram']>0 and (x['rsi']>=55 if side==1 else x['rsi']<=45)
    opposite=snapshot.get('regime')==('TRENDING_DOWN' if side==1 else 'TRENDING_UP') or snapshot.get('structure')==('BREAKOUT_DOWN' if side==1 else 'BREAKOUT_UP')
    keep=healthy and stack and momentum and not opposite
    fs='UNKNOWN'
    if flow:
        try:
            d=float(flow['delta_ratio']); gap=float(flow['max_gap_s']); spread=float(flow['spread_med'])
            if all(math.isfinite(v) for v in (d,gap,spread)) and gap<=5 and 0<spread<=5:
                fs='OPPOSES' if side*d<=-.20 else 'NO_STRONG_OPPOSITION'
        except (ValueError,KeyError):pass
    why=[name for name,ok in [('health',healthy),('ema_stack',stack),('momentum',momentum),('regime_structure',not opposite)] if not ok]
    return {'price_keep':keep,'flow_keep':keep and fs!='OPPOSES','reason':','.join(why) or 'ALIGNED',
            'flow_status':fs,'thesis':'CONTINUATION' if keep else 'WAIT_OR_REASSESS',
            'invalidation':'Loss of EMA stack, momentum or health invalidates this entry thesis; original position exits unchanged.'}


def context(doc,at):
    inputs=(doc or {}).get('inputs',{});news=inputs.get('news_context',{});gift=inputs.get('gift_context',{})
    eligible=0;bad=0
    for a in news.get('articles',[]):
        try:
            stamps=[datetime.fromisoformat(a[k].replace('Z','+00:00')) for k in ('published_at','observed_at')]
            if all(t.tzinfo and t<=at for t in stamps) and (at-stamps[0]).total_seconds()<=86400:eligible+=1
            else:bad+=1
        except (KeyError,ValueError,TypeError):bad+=1
    return {'news_status':news.get('status','UNKNOWN'),'eligible_articles':eligible if news.get('status')=='AVAILABLE' else 0,
            'future_or_invalid_articles':bad,'gift_status':gift.get('status','UNKNOWN'),
            'gift_direction_status':gift.get('nifty_alignment',{}).get('status','UNKNOWN'),
            'recorded_ai':(doc or {}).get('ai',{}).get('decision','UNKNOWN')}


def metrics(trades,key):
    kept=[r for r in trades if key=='baseline' or r[key]]
    dropped=[r for r in trades if r not in kept]
    return {'trades':len(kept),'wins':sum(r['net']>0 for r in kept),'losses':sum(r['net']<0 for r in kept),
            'net':round(sum(r['net'] for r in kept),2),
            'missed_winning_pnl':round(sum(r['net'] for r in dropped if r['net']>0),2),
            'avoided_loss':round(-sum(r['net'] for r in dropped if r['net']<0),2)}


def paired_interval(trades,key):
    day=defaultdict(float)
    for r in trades:day[r['day']]+=(r['net'] if r[key] else 0)-r['net']
    v=list(day.values())
    if len(v)<2:return None
    rng=random.Random(20261030)
    boot=sorted(sum(rng.choices(v,k=len(v))) for _ in range(5000))
    return {'paired_delta':round(sum(v),2),'descriptive_session_bootstrap_95pct':[round(boot[125],2),round(boot[4874],2)],
            'sessions_with_priced_trades':len(v),'warning':'Small exposed sample; repeated research and dependence not corrected; not confirmatory.'}


def main():
    if OUT.exists():raise SystemExit('Refuse overwrite')
    OUT.mkdir(parents=True)
    days=sorted(p.name for p in DATA.glob('20??-??-??') if '2026-10-08'<=p.name<='2026-10-30' and p.is_dir())
    paths=[PROTOCOL,Path(__file__),ROOT/'research/session_learning.py']
    for day in days:
        paths += [DATA/day/n for n in ('paper_trades.csv','market_snapshots.csv','decision_inputs.csv','system_events.csv') if (DATA/day/n).exists()]
        p=DATA/'research/orderflow'/f'{day}.csv'
        if p.exists():paths.append(p)
    paths+=list((DATA/'runs').glob('*.json'))
    paths+=list((ROOT/'research/reports/daily/jobs').glob('*.json'))
    hashes={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    (OUT/'registration.json').write_text(json.dumps({'protocol':json.loads(PROTOCOL.read_text()),'hashes':hashes},indent=2))
    latest={}
    for day in days:
        for r in rows(DATA/day/'paper_trades.csv'):latest[r['position_id']]=(day,r)
    runs=[json.loads(p.read_text(encoding='utf-8')) for p in (DATA/'runs').glob('*.json')]
    outputs=[];excluded=[];coverage={}
    for day in days:
        snapshots=rows(DATA/day/'market_snapshots.csv');inputs=rows(DATA/day/'decision_inputs.csv')
        flows={r['time']:r for r in rows(DATA/'research/orderflow'/f'{day}.csv')}
        reasons=finality(DATA,day,runs)
        job=ROOT/'research/reports/daily/jobs'/f'{day}.json'
        if job.exists() and json.loads(job.read_text()).get('state')=='FAILED':reasons.append('STRICT_EVIDENCE_FAILED')
        coverage[day]={'readiness_reasons':reasons,'snapshots':len(snapshots),'decision_inputs':len(inputs),'flow_bars':len(flows)}
        for pid,(folder,r) in latest.items():
            if folder!=day:continue
            if r.get('status')!='CLOSED' or not r.get('exit_premium') or not r.get('total_pnl'):
                excluded.append({'id':pid,'reason':'OPEN_OR_UNPRICED'});continue
            at=datetime.fromisoformat(r['opened_at']);s=asof(snapshots,at);di=asof(inputs,at)
            if s is not None and datetime.fromisoformat(s['candle_start'])+timedelta(minutes=5)>at:s=None
            # Ledger encodes whole seconds; exact same-second cycle association is
            # for context coverage only, never changes the price/filter result.
            same=[v for v in inputs if datetime.fromisoformat(v['timestamp']).replace(microsecond=0)==at]
            if di is None and len(same)==1:di=same[0]
            doc=json.loads(di['input_json']) if di else None
            context_at=datetime.fromisoformat(di['timestamp']) if di else at
            flow=flows.get(s['candle_start'][11:16]) if s else None
            decision=review(s,r['direction'],flow)
            outputs.append({'id':pid,'day':day,'opened_at':r['opened_at'],'direction':r['direction'],
                            'net':float(r['total_pnl']),'quantity':r['quantity'],'exit_reason':r['exit_reason'],
                            'finality_qualified':not reasons,'quarantine':reasons,
                            'fee_recorded':bool(r.get('charges')),'context_cycle_at':context_at.isoformat(),
                            'context_association':'SAME_SECOND_LEDGER_PRECISION' if context_at>at else 'STRICT_ASOF',
                            **decision,**context(doc,context_at)})
    results={}
    for label,cohort in [('ALL_PRICED_DIAGNOSTIC',outputs),('FINALITY_QUALIFIED',[r for r in outputs if r['finality_qualified']])]:
        results[label]={'baseline':metrics(cohort,'baseline'),'price_context':metrics(cohort,'price_keep'),
                        'price_plus_flow_proxy':metrics(cohort,'flow_keep'),'no_trade':{'trades':0,'net':0},
                        'price_paired':paired_interval(cohort,'price_keep'),'flow_paired':paired_interval(cohort,'flow_keep')}
    (OUT/'results.json').write_text(json.dumps({'results':results,'coverage':coverage,'excluded':excluded,'trade_reviews':outputs},indent=2))
    with (OUT/'trade_reviews.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(outputs[0]));w.writeheader();w.writerows(outputs)
    for p,h in hashes.items():
        if hashlib.sha256((ROOT/p).read_bytes()).hexdigest()!=h:raise RuntimeError('Inputs changed')
    print(json.dumps(results,indent=2))
    print('Coverage:',dict(Counter(r['news_status'] for r in outputs)), 'GIFT:',dict(Counter(r['gift_direction_status'] for r in outputs)))
    print('Excluded:',excluded)


if __name__=='__main__':main()
