"""Offline, prefix-only chart review. Never changes engine rules or source data."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from app.analysis.chart_context import analyze
from app.config.settings import load_settings
from app.indicators.technical import ema
from app.market_data.models import Candle
from app.positions.charges import round_trip_charges

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'research/reports/two_session_20261028_29_v1'
PROTOCOL = ROOT / 'research/protocols/two_session_chart_review_v1.json'
DAYS = ('2026-10-28', '2026-10-29')
STEP = timedelta(minutes=5)


def read(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def load(day):
    rows = read(ROOT / 'data' / day / 'candles_5m.csv')
    seen, conflict = {}, []
    for r in rows:
        if r['closed'] != 'true' or r['instrument_key'] != 'NSE_INDEX|Nifty 50':
            continue
        t = datetime.fromisoformat(r['timestamp'])
        if t.date().isoformat() > day or not '09:15' <= t.strftime('%H:%M') <= '15:10':
            continue
        c = Candle(r['instrument_key'], t, 5, *[float(r[k]) for k in ('open','high','low','close')],
                   volume=float(r['volume']), closed=True)
        if t in seen and seen[t] != c:
            conflict.append(t.isoformat())
        seen[t] = c
    return sorted(seen.values(), key=lambda c:c.start), conflict


def trend(bars, minutes):
    groups = defaultdict(list)
    n = minutes // 5
    for b in bars:
        anchor = b.start.replace(hour=9,minute=15,second=0,microsecond=0)
        k = (b.start.date(), (b.start-anchor)//timedelta(minutes=minutes))
        groups[k].append(b)
    closes=[]
    for (day, bucket), g in sorted(groups.items()):
        expected = g[0].start.replace(hour=9,minute=15,second=0,microsecond=0)+timedelta(minutes=bucket*minutes)
        if len(g)==n and all(b.start==expected+i*STEP for i,b in enumerate(g)):
            closes.append(g[-1].close)
    if len(closes)<21:
        return None
    a,b=ema(closes,9),ema(closes,21)
    return 1 if closes[-1]>a>b else -1 if closes[-1]<a<b else 0


def atr(bars):
    tr=[]
    for i,b in enumerate(bars):
        p=bars[i-1].close if i else b.open
        tr.append(max(b.high-b.low,abs(b.high-p),abs(b.low-p)))
    a=tr[0]
    for v in tr[1:]:
        a=(13*a+v)/14
    return a


def frame(bars, flow=None):
    """Input MUST be the closed prefix. Zone and Fib touches use prior-known anchors."""
    b=bars[-1]; now=b.start+STEP
    ctx=analyze(bars,now); prior=analyze(bars[:-1],b.start)
    events=[]
    def add(name,side):
        if (name,side) not in events: events.append((name,side))
    e=ctx['ema']; r=ctx['rsi']; mh=ctx['macd']['histogram']
    momentum=0
    if all(v is not None for v in (e['9'],e['21'],e['50'],r,mh)):
        if b.close>e['9']>e['21']>e['50'] and r>=55 and mh>0: momentum=1
        if b.close<e['9']<e['21']<e['50'] and r<=45 and mh<0: momentum=-1
    if momentum:add('EMA_RSI_MACD',momentum)
    for p in ctx['candlesticks']:
        if p=='BULLISH_ENGULFING':add('ENGULFING',1)
        if p=='BEARISH_ENGULFING':add('ENGULFING',-1)
    for p in ctx['liquidity_sweeps']:
        add('SWEEP_FADE',1 if p['side']=='LOW_REJECTION' else -1)
    for p in ctx['chart_patterns']:
        add('RANGE_BREAKOUT',1 if p.endswith('_UP') else -1)
    if bars[-2].start.date()==b.start.date():
        for z in prior['fvg']:
            side=1 if z['side']=='DEMAND' else -1
            if b.low<=z['high'] and b.high>=z['low']:
                if side==1 and b.close>z['high']:add('FVG_RETEST',1)
                if side==-1 and b.close<z['low']:add('FVG_RETEST',-1)
            if side==1 and b.close<z['low']:add('IFVG_FLIP',-1)
            if side==-1 and b.close>z['high']:add('IFVG_FLIP',1)
        for z in prior['supply_demand']:
            if b.low<=z['high'] and b.high>=z['low']:
                if z['side']=='DEMAND' and b.close>z['high']:add('DEMAND_RETEST',1)
                if z['side']=='SUPPLY' and b.close<z['low']:add('SUPPLY_RETEST',-1)
        fib=prior['fibonacci']
        if fib:
            lo,hi=sorted([fib['retracements']['0.5'],fib['retracements']['0.618']])
            if b.low<=hi and b.high>=lo:
                if fib['end']>fib['start'] and b.close>hi:add('FIB_50_618',1)
                if fib['end']<fib['start'] and b.close<lo:add('FIB_50_618',-1)
    # Strict 2+2 pivots known before the current bar, no future-bar confirmation.
    piv=[]
    old=bars[:-1]
    for i in range(2,len(old)-2):
        q=old[i]; ns=old[i-2:i]+old[i+1:i+3]
        if all(q.high>x.high for x in ns):piv.append(('H',q.high))
        if all(q.low<x.low for x in ns):piv.append(('L',q.low))
    for kind,side in [('H',1),('L',-1)]:
        level=next((v for k,v in reversed(piv) if k==kind),None)
        if level is not None and side*(b.close-level)>0 and side*(old[-1].close-level)<=0:
            add('CONFIRMED_SWING_BREAK',side)
    mt15,mt60=trend(bars,15),trend(bars,60)
    if momentum and mt15==mt60==momentum:add('MTF_ALIGNMENT',momentum)
    fs=0
    if flow and float(flow['max_gap_s'])<=5 and float(flow['spread_med'])<=5:
        d=float(flow['delta_ratio'])
        if d>=.2 and b.close>b.open:fs=1
        if d<=-.2 and b.close<b.open:fs=-1
    if fs:add('FLOW_PRICE',fs)
    structural=[s for name,s in events if name not in ('FLOW_PRICE','EMA_RSI_MACD','MTF_ALIGNMENT')]
    if momentum and momentum in structural:add('STRUCTURE_MOMENTUM',momentum)
    if momentum and momentum in structural and fs==momentum:add('STRUCTURE_MOMENTUM_FLOW',momentum)
    today=[c for c in bars if c.start.date()==b.start.date()]
    return {'at':now.isoformat(),'bar_start':b.start.isoformat(),'spot':b.close,'atr':atr(bars[-300:]),
            'rsi':r,'ema9':e['9'],'ema21':e['21'],'ema50':e['50'],'macd_hist':mh,
            'mtf15':mt15,'mtf60':mt60,'pseudo_vwap':sum((c.high+c.low+c.close)/3 for c in today)/len(today),
            'flow':flow,'fibonacci_prior':prior['fibonacci'],'fvg':ctx['fvg'],
            'supply_demand':ctx['supply_demand'],'candlesticks':ctx['candlesticks'],'events':events}


def select_quote(rows, at, strike, expiry=None):
    choices=[]
    for r in rows:
        t=datetime.fromisoformat(r['timestamp'])
        if 0<=(t-at).total_seconds()<=30 and float(r['strike'])==strike and (expiry is None or r['expiry']==expiry):
            choices.append(r)
    return min(choices,key=lambda r:r['timestamp']) if choices else None


def simulate(signal,side,bars,quotes,settings):
    at=datetime.fromisoformat(signal['at']); entry=signal['spot']; a=signal['atr']
    result={'entry_at':signal['at'],'direction':'CALL' if side==1 else 'PUT','spot_entry':entry,
            'stop':entry-side*a,'target':entry+side*1.5*a,'status':'UNPRICED'}
    expiry_at=at+timedelta(minutes=30)
    future=[c for c in bars if at<c.start+STEP<=expiry_at]
    prior=at; exit_bar=None; reason='TIME_30M'
    for b in future:
        if b.start+STEP-prior!=STEP:
            return result|{'reason':'CANDLE_GAP'}
        prior=b.start+STEP
        move=side*(b.close-entry)
        if move<=-a:reason='CLOSE_STOP';exit_bar=b;break
        if move>=1.5*a:reason='CLOSE_TARGET';exit_bar=b;break
        if b.start+STEP==expiry_at:exit_bar=b;break
    if exit_bar is None:return result|{'reason':'NO_COMPLETE_EXIT_PATH'}
    end=exit_bar.start+STEP
    result.update(exit_at=end.isoformat(),spot_exit=exit_bar.close,exit_reason=reason,
                  index_points=side*(exit_bar.close-entry),
                  mfe_points=max(side*(c.high-entry) if side==1 else side*(c.low-entry) for c in future if c.start<=exit_bar.start),
                  mae_points=min(side*(c.low-entry) if side==1 else side*(c.high-entry) for c in future if c.start<=exit_bar.start))
    strike=int((entry+25)//50)*50
    q=select_quote(quotes,at,strike)
    if q is None:return result|{'reason':'NO_ENTRY_SNAPSHOT','strike':strike}
    z=select_quote(quotes,end,strike,q['expiry']); prefix='ce' if side==1 else 'pe'
    if z is None:return result|{'reason':'NO_EXIT_SNAPSHOT','strike':strike}
    try:
        ask,bid=float(q[prefix+'_ask']),float(z[prefix+'_bid'])
        for row in (q,z):
            bb,aa=float(row[prefix+'_bid']),float(row[prefix+'_ask'])
            if not 0<bb<=aa:raise ValueError()
    except (ValueError,KeyError):return result|{'reason':'INVALID_QUOTE','strike':strike}
    units=65
    fees=round_trip_charges(ask,bid,units,settings)
    return result|{'status':'MODELED_SNAPSHOT_FILL','reason':'NOT_EXCHANGE_FRESHNESS_VERIFIED',
                   'strike':strike,'expiry':q['expiry'],'entry_quote_at':q['timestamp'],'exit_quote_at':z['timestamp'],
                   'ask_in':ask,'bid_out':bid,'units':units,'premium_required':ask*units,
                   'over_20k':ask*units>20000,'fees':fees,'gross':(bid-ask)*units,
                   'net':(bid-ask)*units-fees,'stress_net':(bid-ask)*units-fees-.005*(ask+bid)*units,
                   'iv_in':q[prefix+'_iv'],'iv_out':z[prefix+'_iv'],
                   'theta_in':q[prefix+'_theta'],'delta_in':q[prefix+'_delta']}


def export_csv(path,rows):
    if not rows:return
    keys=list(dict.fromkeys(k for r in rows for k in r))
    with path.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=keys);w.writeheader()
        for r in rows:w.writerow({k:json.dumps(v) if isinstance(v,(list,dict)) else v for k,v in r.items()})


def main():
    if OUT.exists():raise SystemExit('Refusing to overwrite review artifact')
    OUT.mkdir(parents=True)
    settings=load_settings()
    paths=[PROTOCOL,Path(__file__)]
    for d in DAYS:
        paths += [ROOT/'data'/d/n for n in ('candles_5m.csv','option_chain.csv','market_snapshots.csv','paper_trades.csv')]
        paths.append(ROOT/'data/research/orderflow'/f'{d}.csv')
    hashes={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    manifest={'protocol':json.loads(PROTOCOL.read_text()),'input_sha256':hashes,
              'charge_parameters':{k:v for k,v in asdict(settings.risk).items() if k in
                ('charges_enabled','brokerage_per_order','stt_sell_percent','exchange_txn_percent','sebi_fee_percent','stamp_duty_buy_percent','gst_percent')}}
    (OUT/'registration.json').write_text(json.dumps(manifest,indent=2))
    all_events=[]; summary={}; frames_by_day={}
    for day in DAYS:
        bars,conflict=load(day); own=[b for b in bars if b.start.date().isoformat()==day]
        quotes=read(ROOT/'data'/day/'option_chain.csv')
        flows={r['time']:r for r in read(ROOT/'data/research/orderflow'/f'{day}.csv')}
        snapshots={r['candle_start']:r for r in read(ROOT/'data'/day/'market_snapshots.csv')}
        seen=set();previous=set();records=[]
        for i,b in enumerate(bars):
            if b.start.date().isoformat()!=day:continue
            fr=frame(bars[:i+1],flows.get(b.start.strftime('%H:%M')))
            snap=snapshots.get(b.start.isoformat(),{})
            fr['chain_context']={k:snap.get(k) for k in ('pcr_oi','pcr_oi_change','atm_iv','vix','option_bias','regime','structure','system_health','feed_state')}
            records.append(fr)
            current=set(fr['events'])
            if '09:30'<=datetime.fromisoformat(fr['at']).strftime('%H:%M')<='14:30':
                for name,side in sorted(current-previous):
                    trade=simulate(fr,side,own,quotes,settings)
                    all_events.append({'day':day,'family':name,'primary_first':name not in seen,**trade,
                                       'rsi':fr['rsi'],'macd_hist':fr['macd_hist'],'mtf15':fr['mtf15'],'mtf60':fr['mtf60'],
                                       'delta_ratio':(fr['flow'] or {}).get('delta_ratio'), 'engine_state':snap.get('signal_state')})
                    seen.add(name)
            previous=current
        frames_by_day[day]=records
        expected=[own[0].start+i*STEP for i in range(72)]
        summary[day]={'bars':len(own),'conflicting_timestamps':conflict,
                      'missing_regular_bars':[x.isoformat() for x in expected if x not in {b.start for b in own}],
                      'open':own[0].open,'high':max(b.high for b in own),'low':min(b.low for b in own),'last_close_1515':own[-1].close,
                      'flow_gappy_bars':sum(float(r['max_gap_s'])>5 for r in flows.values()),
                      'source_warning':'Post-15:10 starts excluded; option snapshot collection timestamp does not certify underlying quote age.'}
        export_csv(OUT/f'{day}-features.csv',records)
    export_csv(OUT/'all_candidate_episodes.csv',all_events)
    primary=[r for r in all_events if r['primary_first']]
    export_csv(OUT/'primary_candidates.csv',primary)
    (OUT/'summary.json').write_text(json.dumps({'days':summary,'primary':primary,'episodes':len(all_events)},indent=2))
    for path,digest in hashes.items():
        if hashlib.sha256((ROOT/path).read_bytes()).hexdigest()!=digest:raise RuntimeError('Input changed: '+path)
    lines=['# October 28-29 chart replay (exploratory)','',
           'Signals use closed-bar prefixes only. First event per family/day is the primary comparison. All episodes are exported; overlapping trades MUST NOT be summed as a portfolio.',
           'One lot = 65 units. Buy recorded ask, sell recorded bid, configured fees. Stress adds 0.5% per side. These are modeled snapshot fills, not verified historical executable quotes.',
           'Stops/targets are checked at 5m CLOSE, not intrabar: 1 ATR stop, 1.5 ATR target, 30-minute timeout. This differs from live tick risk monitoring. No tuning or live-rule change.',
           'IFVG means first close through the opposite boundary of a previously open FVG. Fib uses previous-bar confirmed anchors. Order flow is estimated from futures snapshots, not exchange aggressor trades.',
           '','| Day | Signal at IST | Family | Side | Strike | Exit | Net Rs | Stress Rs |','|---|---|---|---|---:|---|---:|---:|']
    for r in primary:
        net=f"{r['net']:.2f}" if 'net' in r else 'UNPRICED'
        stress=f"{r['stress_net']:.2f}" if 'stress_net' in r else ''
        lines.append(f"| {r['day']} | {r['entry_at'][11:16]} | {r['family']} | {r['direction']} | {r.get('strike','')} | {r.get('exit_at','')[11:16]} {r.get('exit_reason',r.get('reason',''))} | {net} | {stress} |")
    lines+=['','## Coverage and limitations',json.dumps(summary,indent=2),
            '\nOctober 29 has unresolved session cleanup in the prior audit; treat its results as quarantined diagnostics. Neither day is an independent holdout.',
            'OI changes do not identify buyer/seller intent. IV and theta are captured as context; do not subtract theta again from observed premium changes. Index pseudo-VWAP has no traded index volume.',
            'No claim about every named chart pattern: this review implements the explicitly defined families above. Tick-perfect stop fills, true order-flow delta, hidden liquidity and causality cannot be inferred from these records.']
    (OUT/'report.md').write_text('\n'.join(lines),encoding='utf-8')
    plot(frames_by_day,primary)
    print(json.dumps({'output':str(OUT),'episodes':len(all_events),'primary':len(primary),'priced':sum('net' in r for r in primary)},indent=2))


def plot(days, primary):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as md
    for day, rows in days.items():
        fig,axs=plt.subplots(3,1,figsize=(15,9),sharex=True,gridspec_kw={'height_ratios':[3,1,1]})
        ts=[datetime.fromisoformat(r['at']) for r in rows]
        for key,label in [('spot','NIFTY close'),('ema9','EMA9'),('ema21','EMA21'),('ema50','EMA50')]:
            axs[0].plot(ts,[r[key] for r in rows],label=label,linewidth=1.2)
        for r in primary:
            if r['day']==day and r['family'] in ('STRUCTURE_MOMENTUM','STRUCTURE_MOMENTUM_FLOW','IFVG_FLIP','FIB_50_618'):
                t=datetime.fromisoformat(r['entry_at']);axs[0].scatter(t,r['spot_entry'],marker='^' if r['direction']=='CALL' else 'v',s=65)
                axs[0].annotate(r['family'],(t,r['spot_entry']),fontsize=7,rotation=20,xytext=(2,10),textcoords='offset points')
        axs[0].legend(loc='upper left',ncol=4);axs[0].set_title(day+' | Exploratory closed-bar replay, not a profitable-strategy claim')
        axs[1].plot(ts,[r['rsi'] for r in rows],color='purple');axs[1].axhline(55,color='gray',ls='--');axs[1].axhline(45,color='gray',ls='--');axs[1].set_ylabel('RSI14')
        vals=[float(r['flow']['delta_ratio']) if r['flow'] else float('nan') for r in rows]
        axs[2].bar(ts,vals,width=.0025,color=['green' if v>=0 else 'red' for v in vals]);axs[2].set_ylabel('Estimated futures\ndelta / volume')
        axs[2].xaxis.set_major_formatter(md.DateFormatter('%H:%M',tz=ts[0].tzinfo));axs[2].set_xlabel('IST: bar-close availability time')
        for ax in axs:ax.grid(alpha=.2)
        fig.tight_layout();fig.savefig(OUT/f'{day}-chart.png',dpi=140);plt.close(fig)


if __name__=='__main__':main()
