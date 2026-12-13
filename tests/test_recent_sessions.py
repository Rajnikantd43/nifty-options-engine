"""No provider requests or production writes: bounded recent-session adapter."""
import csv
from datetime import datetime, timedelta

import pytest

from app.utils.time_utils import IST
from research.lab import recent_sessions as recent
from research.lab.contracts import Decision
from research.lab.orchestrator import BoundedResearchOrchestrator
from tests.test_research_tournament import make_day


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as handle:
        writer=csv.DictWriter(handle, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def candles(day, interval, ticks=5):
    start=datetime.fromisoformat(day+'T09:15:00+05:30')
    return [dict(timestamp=(start+timedelta(minutes=i*interval)).isoformat(), instrument_key='NSE_INDEX|Nifty 50',
                 interval_minutes=str(interval), open=100, high=101, low=99, close=100,
                 closed='true', tick_count=ticks) for i in range(360//interval)]


def seed(root, day, *, warmup=False, vix=20):
    bars=candles(day, 5)
    if warmup:
        bars=candles('2026-10-07', 5, ticks=0)+bars
    write(root/day/'candles_5m.csv', bars)
    write(root/day/'candles_1m.csv', candles(day, 1))
    write(root/day/'market_snapshots.csv', [dict(timestamp=day+'T15:10:00+05:30', vix=vix)])


def test_cutoff_never_opens_future_session_and_vix_is_previous_only(tmp_path, monkeypatch):
    for day in ('2026-10-08','2026-10-09','2026-10-16'):
        seed(tmp_path, day, warmup=day=='2026-10-08', vix=20 if day.endswith('08') else 90)
    original=recent.rows
    def guarded(path):
        assert '2026-10-16' not in str(path)
        return original(path)
    monkeypatch.setattr(recent, 'rows', guarded)
    days,data,quality,files,warm=recent.load_sessions(tmp_path,'2026-10-08','2026-10-15')
    assert [d.date for d in days]==['2026-10-08','2026-10-09']
    assert days[0].expected==0
    assert days[1].expected==pytest.approx(100*.2/(252**.5))
    assert quality['2026-10-09']['prior_vix_day']=='2026-10-08'
    assert warm['bars']==72 and not data['2026-10-09']['bad']
    assert all('2026-10-16' not in f for f in files)


def test_missing_minute_and_bootstrap_bars_are_not_qualified(tmp_path):
    seed(tmp_path, '2026-10-08', warmup=True)
    m=candles('2026-10-08',1)
    write(tmp_path/'2026-10-08/candles_1m.csv', m[1:])
    b=candles('2026-10-08',5)
    b[1]['tick_count']=0
    write(tmp_path/'2026-10-08/candles_5m.csv',candles('2026-10-07',5)+b)
    days,data,quality,files,warm=recent.load_sessions(tmp_path,'2026-10-08','2026-10-15')
    assert quality['2026-10-08']['unqualified_5m_slots']==['09:15','09:20']
    reasons=recent.qualify(days[0], {'exit_time':'10:00'}, data,quality,warm)
    assert reasons


@pytest.mark.parametrize('field,value', [('close','nan'),('high','90'),('closed','false'),('timestamp','2026-10-08T09:15:00')])
def test_invalid_candles_fail_quality(field,value):
    row=candles('2026-10-08',5)[0]
    row[field]=value
    bars,_,checks=recent.parse_bars([row],'2026-10-08',5)
    assert not bars and checks['invalid_rows']==1


def test_duplicate_timestamp_never_silently_replaces_a_bar():
    row=candles('2026-10-08',5)[0]
    bars,_,checks=recent.parse_bars([row,row],'2026-10-08',5)
    assert len(bars)==1 and checks['duplicate_slots']==1


def test_existing_rule_used_and_small_sample_cannot_promote():
    day=make_day((106,108,104.5,107))
    bundle=([day], {day.date:{'bad':set()}}, {day.date:{'invalid_rows':0,'duplicate_slots':0}}, {}, {'bars':72})
    hypothesis=recent.make_hypothesis('FIXTURE','TC-A-RETEST',day.date,day.date)
    adapter=recent.RecentAdapter('TC-A-RETEST',bundle,'fingerprint',{'returncode':0})
    result=BoundedResearchOrchestrator().run(hypothesis,adapter=adapter)
    assert result.record.decision==Decision.INSUFFICIENT_EVIDENCE
    assert adapter.evidence['summary']['complete_trades']==1
    original=recent.screen_round4.s12(day)
    actual=adapter.evidence['daily'][0]['trade']
    assert actual['net']==original['net'] and actual['exit_time']==original['exit_time']
    assert adapter.evidence['stress']['mean_net_points']==pytest.approx(original['net']-4)


def test_gaps_after_exit_do_not_change_completed_path():
    day=make_day((106,108,104.5,107))
    data={day.date:{'bad':{day.date+'T14:00:00+05:30'}}}
    quality={day.date:{'invalid_rows':0,'duplicate_slots':0}}
    assert not recent.qualify(day,{'exit_time':'10:00'},data,quality,{'bars':72})


def test_hypothesis_discloses_exposure_without_changing_frozen_rule():
    h=recent.make_hypothesis('FIXTURE','S1','2026-10-08','2026-10-15')
    assert h.post_hoc and h.parameters['promotion_allowed'] is False
    assert 'NOT a pristine' in h.test_period
    assert recent.RULES['S1'] is recent.screen.s1


def test_a_dated_folder_without_candles_is_not_a_session_and_not_counted(tmp_path):
    """9 Nov: an empty 2026-10-20 folder pushed the nightly review over its 20-session bound."""
    start = datetime(2026, 10, 1)
    days = [(start + timedelta(days=i)).date().isoformat() for i in range(20)]
    for i, day in enumerate(days):
        seed(tmp_path, day, warmup=i == 0)
    (tmp_path / '2026-10-10x').mkdir()                    # not a date: ignored as before
    (tmp_path / '2026-10-21').mkdir()                     # no session recorded that day
    loaded = recent.load_sessions(tmp_path, days[0], '2026-10-21')[0]
    assert len(loaded) == 20 and '2026-10-21' not in [d.date for d in loaded]
