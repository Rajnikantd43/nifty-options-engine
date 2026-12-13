"""Independent S3 round-2 V-BUY, written from spec before option_sim.py review."""
import csv
from datetime import datetime, time, timedelta
import json
from pathlib import Path
import statistics
from research.codex_s1 import HISTORY, load, outcome, save


def wilder(days):
    values, seed, atr, previous = {}, [], None, None
    for bars in days.values():
        for bar in bars:
            tr = bar.h-bar.l if previous is None else max(bar.h-bar.l,abs(bar.h-previous),abs(bar.l-previous))
            previous=bar.c
            if atr is None:
                seed.append(tr)
                if len(seed)==14:
                    atr=sum(seed)/14
            else:
                atr=(13*atr+tr)/14
            if atr is not None:
                values[bar.start]=atr
    return values


def signals(days):
    atrs=wilder(days)
    trades=[]
    previous=None
    for day,bars in days.items():
        prev=previous
        previous=bars[-1].c
        if day < '2024-10-01' or not prev:
            continue
        lookup={b.start.time():i for i,b in enumerate(bars)}
        if any(t not in lookup for t in (time(9,15),time(9,20),time(9,25),time(15,10))):
            continue
        opening=bars[lookup[time(9,15)]].o
        gap=opening/prev-1
        if not 0.002 <= abs(gap) < 0.006:
            continue
        i=lookup[time(9,25)]; bar=bars[i]
        direction=-1 if gap>0 and bar.c<opening else 1 if gap<0 and bar.c>opening else 0
        if not direction or bar.start not in atrs:
            continue
        stop=(max(b.h for b in bars[:i+1])+0.25*atrs[bar.start] if direction==-1
              else min(b.l for b in bars[:i+1])-0.25*atrs[bar.start])
        risk=abs(bar.c-stop)
        if direction*(prev-bar.c) < 0.5*risk:
            continue
        trade=outcome(day,bars,i,direction,stop,prev)
        if trade:
            trades.append(trade)
    return trades


def fees(price,lot,sell):
    turnover=price*lot
    exchange=turnover*0.03503/100
    sebi=turnover*0.0001/100
    return 20+exchange+sebi+(20+exchange+sebi)*0.18+turnover*(0.15 if sell else 0.003)/100


def price_at(path,stamp):
    if not path.exists():
        return None
    found=None
    with path.open(encoding='utf-8-sig',newline='') as stream:
        for row in csv.DictReader(stream):
            t=datetime.fromisoformat(row['timestamp'])
            if t.date()==stamp.date() and t<=stamp and (found is None or t>found[0]):
                price=float(row['close'])
                if price>0:
                    found=(t,price)
    return found


def run():
    rows=signals(load('NIFTY','2026-01-31'))
    expiries=sorted(json.loads((HISTORY/'options/expiries.json').read_text()))
    priced=[]; skipped=0
    for trade in rows:
        entry=datetime.fromisoformat(trade['entry_start']); exit_at=datetime.fromisoformat(trade['exit_start'])
        expiry=next((e for e in expiries if e>trade['day']),None)
        if expiry is None:
            skipped+=1; continue
        folder=HISTORY/'options'/expiry
        strike=round(trade['entry']/50)*50
        side='CE' if trade['direction']==1 else 'PE'
        contracts=json.loads((folder/'contracts.json').read_text())
        contract=next((c for c in contracts if float(c['strike_price'])==strike and c['instrument_type']==side),None)
        path=folder/f'{side}_{strike}.csv'
        a,b=price_at(path,entry),price_at(path,exit_at)
        if not contract or a is None or b is None:
            skipped+=1; continue
        lot=int(contract['lot_size'])
        buy=a[1]+max(0.05,a[1]*0.0025)
        sell=max(0,b[1]-max(0.05,b[1]*0.0025))
        costs=fees(buy,lot,False)+fees(sell,lot,True)
        priced.append(dict(trade,expiry=expiry,strike=strike,side=side,lot=lot,buy=buy,sell=sell,
            charges=costs,option_net=(sell-buy)*lot-costs,
            entry_print_age_seconds=(entry-a[0]).total_seconds(),exit_print_age_seconds=(exit_at-b[0]).total_seconds()))
    save('s3_independent_option_is',priced,{'window':'2024-10-01..2026-01-31','signals':len(rows),
        'n':len(priced),'unpriced':skipped,'total_net_rupees':sum(t['option_net'] for t in priced),
        'mean_net_rupees':statistics.mean(t['option_net'] for t in priced) if priced else None,
        'stale_print_trades':sum(t['entry_print_age_seconds']>0 or t['exit_print_age_seconds']>0 for t in priced),
        'R_note':'Option R denominator not specified in lab; not invented for this independent pass.'})


if __name__=='__main__':
    run()
