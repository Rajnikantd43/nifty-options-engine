"""Independent S1 implementation from STRATEGY_LAB; IS only, read-only history.

Written before reading screen.py. No production strategy or broker imports.
"""
import csv
from collections import defaultdict, Counter
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import json
import math
from pathlib import Path
import statistics

HISTORY = Path(r'C:\NiftyData\history')
OUTPUT = Path(__file__).resolve().parents[1] / 'data/research/codex_review'


@dataclass(frozen=True)
class Bar:
    start: datetime
    o: float
    h: float
    l: float
    c: float


def load(name, end):
    days = defaultdict(dict)
    for path in sorted((HISTORY/'index').glob(name+'_5m_*.csv')):
        if path.stem[-7:] > end[:7]:
            continue
        with path.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                if row['timestamp'][:10] > end:
                    continue
                t = datetime.fromisoformat(row['timestamp'])
                if t.tzinfo is None or not time(9,15) <= t.time() <= time(15,25):
                    continue
                prices = [float(row[k]) for k in ('open','high','low','close')]
                if any(not math.isfinite(p) or p <= 0 for p in prices):
                    raise ValueError('Bad price')
                days[t.date().isoformat()][t] = Bar(t, *prices)
    return {day: [bars[t] for t in sorted(bars)] for day, bars in sorted(days.items())}


def exits(bars, entry_index, direction, stop, target):
    for bar in bars[entry_index+1:]:
        if bar.start.time() > time(15,10):
            break
        if (direction == 1 and bar.l <= stop) or (direction == -1 and bar.h >= stop):
            return bar, min(stop,bar.o) if direction == 1 else max(stop,bar.o), 'STOP'
        if (direction == 1 and bar.h >= target) or (direction == -1 and bar.l <= target):
            return bar, target, 'TARGET'
        if bar.start.time() == time(15,10):
            return bar, bar.c, 'TIME'
    return None


def outcome(day, bars, i, direction, stop, target):
    entry = bars[i]
    risk = abs(entry.c-stop)
    exit_row = exits(bars, i, direction, stop, target)
    if risk <= 0 or exit_row is None:
        return None
    bar, price, reason = exit_row
    hours = (bar.start-entry.start).total_seconds()/3600
    gross = direction*(price-entry.c)
    net = gross-4-5*hours
    return dict(day=day, entry_start=entry.start.isoformat(), exit_start=bar.start.isoformat(),
                direction=direction, entry=entry.c, stop=stop, target=target, risk=risk,
                exit=price, reason=reason, hours=hours, gross=gross, net=net, R=net/risk)


def s1(days, vix):
    trades, missing = [], Counter()
    previous = None
    for day, bars in days.items():
        earlier_vix = [d for d in vix if d < day]
        expected = previous*vix[earlier_vix[-1]][-1].c/100/math.sqrt(252) if previous and earlier_vix else None
        previous = bars[-1].c
        lookup = {b.start.time(): b for b in bars}
        opening_times = [time(9, minute) for minute in (15,20,25,30,35,40)]
        if expected is None or not all(t in lookup for t in opening_times) or time(15,10) not in lookup:
            missing['missing_reference_or_required_bar'] += 1
            continue
        high, low = max(lookup[t].h for t in opening_times), min(lookup[t].l for t in opening_times)
        for i, bar in enumerate(bars):
            if not time(9,45) <= bar.start.time() < time(13):
                continue
            direction = 1 if bar.c > high else -1 if bar.c < low else 0
            if not direction:
                continue
            stop = max(low,bar.c-0.5*expected) if direction == 1 else min(high,bar.c+0.5*expected)
            target = bar.c + direction*2*abs(bar.c-stop)
            trade = outcome(day,bars,i,direction,stop,target)
            if trade:
                trades.append(trade)
            break
    return trades, dict(missing)


def summary(trades):
    return {'n':len(trades), 'mean_R':statistics.mean(t['R'] for t in trades) if trades else None,
            'mean_net_points':statistics.mean(t['net'] for t in trades) if trades else None,
            'total_net_points':sum(t['net'] for t in trades),
            'exits':dict(Counter(t['reason'] for t in trades))}


def save(name, rows, report):
    OUTPUT.mkdir(parents=True,exist_ok=True)
    if rows:
        with (OUTPUT/(name+'.csv')).open('w',newline='',encoding='utf-8') as stream:
            writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
            writer.writeheader(); writer.writerows(rows)
    (OUTPUT/(name+'.json')).write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))


if __name__ == '__main__':
    trades, missing=s1(load('NIFTY','2024-12-31'),load('VIX','2024-12-31'))
    save('s1_independent_is',trades,dict(summary(trades),missing=missing,window='2022-01-03..2024-12-31'))
