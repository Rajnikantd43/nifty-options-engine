"""Bounded exploratory evaluation of frozen rules on closed local sessions.

python -m research.lab.recent_sessions --through 2026-10-15
No network, fitting, future-session reads, live strategy changes or option fills.
"""
import argparse
import csv
import hashlib
import json
import math
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.utils.session_lock import SessionLock
from app.utils.time_utils import IST
from app.utils.durable_artifacts import atomic_json
from research import screen, screen_round4
from research.lab.checkpoint_b import s1_hypothesis
from research.lab.contracts import BacktestResult, DataAvailability
from research.lab.orchestrator import BoundedResearchOrchestrator, ResearchDirector
from research.lab.registry import read_records, write_immutable_json
from research.lab.tournament import FAMILIES, _hypothesis, _summarise

ROOT = Path(__file__).resolve().parents[2]
RULES = {'S1': screen.s1, 'TC-A-RETEST': screen_round4.s12, 'TC-C-REVERSAL': screen_round4.s11}
LIMITS = (
    'EXPLORATORY: previously reviewed sessions, not an independent locked holdout.',
    'Index OHLC signal simulation only; no option fills or rupee profit inference.',
    'Same-bar stop/target ordering uses existing stop-first convention.',
    'Costs are the existing proxy: 4 index points plus 5 points per hour, not broker charges.',
    'No fitting, parameter selection, promotion or live rule changes.',
    'A small recent-session sample cannot establish a trading edge.',
    'Entry/exit clock labels are bar starts; closes become known five minutes later.',
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rows(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def parse_bars(raw, day, interval):
    bars, zero_ticks, invalid, duplicates = {}, set(), 0, 0
    for row in raw:
        if row.get('instrument_key') != 'NSE_INDEX|Nifty 50' or row.get('timestamp', '')[:10] != day:
            continue
        try:
            stamp = datetime.fromisoformat(row['timestamp'])
            if (stamp.tzinfo is None or stamp.utcoffset() != timedelta(hours=5, minutes=30)
                    or stamp.second or stamp.microsecond or stamp.minute % interval):
                raise ValueError('bad exchange timestamp')
            end = time(15, 10) if interval == 5 else time(15, 14)
            if not time(9, 15) <= stamp.time() <= end:
                continue
            if row.get('closed') != 'true' or row.get('interval_minutes') != str(interval):
                raise ValueError('unclosed or wrong interval')
            values = tuple(float(row[k]) for k in ('open', 'high', 'low', 'close'))
            o, h, l, c = values
            if not all(math.isfinite(v) and v > 0 for v in values) or not l <= min(o, c) <= max(o, c) <= h:
                raise ValueError('invalid OHLC')
            key = stamp.isoformat()
            if key in bars:
                duplicates += 1
                continue
            bars[key] = (key, *values)
            if float(row.get('tick_count') or 0) <= 0:
                zero_ticks.add(key)
        except (ValueError, KeyError, TypeError):
            invalid += 1
    return bars, zero_ticks, {'invalid_rows': invalid, 'duplicate_slots': duplicates}


def load_sessions(root, start, end):
    """Open only selected session directories. Warmup comes from the first file."""
    # 9 Nov: a dated folder without candles (no session recorded, e.g. 2026-10-20) is
    # not a session; counting it pushed a 20-session review over its bound every night.
    selected = sorted(p for p in root.iterdir() if p.is_dir() and start <= p.name <= end
                      and len(p.name) == 10 and p.name[4:5] == '-'
                      and (p / 'candles_5m.csv').exists())
    if not selected:
        raise ValueError('no stored sessions in requested interval')
    if len(selected) > 20:
        raise ValueError('recent-session review is bounded to 20 stored sessions per run')
    files, data, quality, prior_vix, warm = {}, {}, {}, {}, {}
    for folder in selected:
        day = date.fromisoformat(folder.name).isoformat()
        paths = [folder / name for name in ('candles_5m.csv', 'candles_1m.csv', 'market_snapshots.csv')]
        for p in paths:
            if p.exists():
                files[str(p.resolve())] = digest(p)
        if not all(p.exists() for p in paths[:2]):
            quality[day] = {'excluded': 'required candle file missing'}
            continue
        raw = rows(paths[0])
        if folder == selected[0]:
            previous = sorted({r.get('timestamp', '')[:10] for r in raw if r.get('timestamp', '')[:10] < start})[-3:]
            for warm_day in previous:
                parsed, _, checks = parse_bars(raw, warm_day, 5)
                if not checks['invalid_rows'] and not checks['duplicate_slots'] and len(parsed) == 72:
                    warm[warm_day] = parsed
        bars, zero, q5 = parse_bars(raw, day, 5)
        minute, _, q1 = parse_bars(rows(paths[1]), day, 1)
        slots = [datetime.combine(date.fromisoformat(day), time(9, 15), IST) + timedelta(minutes=5*i) for i in range(72)]
        bad = set(zero)
        for stamp in slots:
            key = stamp.isoformat()
            parts = [minute.get((stamp + timedelta(minutes=i)).isoformat()) for i in range(5)]
            if key not in bars or not all(parts):
                bad.add(key)
            elif max(abs(a-b) for a, b in zip(bars[key][1:],
                    (parts[0][1], max(p[2] for p in parts), min(p[3] for p in parts), parts[-1][4]))) > .06:
                bad.add(key)
        quality[day] = {'bars_5m': len(bars), 'bars_1m': len(minute), 'bootstrap_or_zero_tick_bars': len(zero),
                        'invalid_rows': q5['invalid_rows'] + q1['invalid_rows'],
                        'duplicate_slots': q5['duplicate_slots'] + q1['duplicate_slots'],
                        'unqualified_5m_slots': sorted(k[11:16] for k in bad)}
        data[day] = {'bars': bars, 'bad': bad}
        observations = []
        for r in (rows(paths[2]) if paths[2].exists() else []):
            try:
                stamp, value = datetime.fromisoformat(r['timestamp']), float(r['vix'])
                if (stamp.tzinfo and stamp.date().isoformat() == day and time(9, 15) <= stamp.time() <= time(15, 15)
                        and math.isfinite(value) and value > 0):
                    observations.append((stamp, value))
            except (ValueError, TypeError, KeyError):
                continue
        if observations:
            prior_vix[day] = max(observations)[1]
    atr, previous_close, previous_day, built = None, None, None, []
    warm_count = sum(len(b) for b in warm.values())
    for day, bars_map in sorted({**warm, **{d: v['bars'] for d, v in data.items()}}.items()):
        ordered = [bars_map[k] for k in sorted(bars_map)]
        if not ordered:
            continue
        prev_close = previous_close
        atrs, vwap, total = [], [], 0.0
        for index, (_, o, h, l, c) in enumerate(ordered, 1):
            tr = h-l if previous_close is None else max(h-l, abs(h-previous_close), abs(l-previous_close))
            atr = tr if atr is None else (13*atr+tr)/14
            atrs.append(atr)
            total += (h+l+c)/3
            vwap.append(total/index)
            previous_close = c
        if day in data:
            vix = prior_vix.get(previous_day)
            expected = prev_close*vix/100/math.sqrt(252) if prev_close and vix else 0
            built.append(screen.Day(day, ordered, atrs, vwap, prev_close or 0, expected, None))
            quality[day]['prior_vix_day'] = previous_day if vix else None
        previous_day = day
    return built, data, quality, files, {'dates': sorted(warm), 'bars': warm_count,
        'method': 'Wilder ATR seeded from at most three pre-window bootstrap sessions; continuous thereafter'}


def qualify(day, trade, data, quality, warmup):
    reasons = []
    if warmup['bars'] < 72:
        reasons.append('insufficient pre-window ATR warmup')
    q = quality[day.date]
    if q['invalid_rows'] or q['duplicate_slots']:
        reasons.append('invalid or duplicate session rows')
    if trade.get('incomplete') or trade.get('unresolved'):
        reasons.append('existing evaluator reports incomplete exit path')
    end = trade.get('exit_time', '15:10')
    if any(k[11:16] <= end for k in data[day.date]['bad']):
        reasons.append('missing, zero-tick or inconsistent bars before/during trade')
    return reasons


class RecentAdapter:
    def __init__(self, family, bundle, fingerprint, tests):
        self.family, self.bundle, self.fingerprint, self.tests = family, bundle, fingerprint, tests
        self.evidence = {}

    def validate_implementation(self, hypothesis):
        return hypothesis.strategy_id == self.family and (screen.FRICTION_POINTS, screen.DECAY_POINTS_PER_HOUR, screen.EXIT_BAR) == (4, 5, '15:10')

    def run_unit_tests(self, hypothesis):
        return self.tests['returncode'] == 0

    def backtest(self, hypothesis):
        days, data, quality, _, warmup = self.bundle
        records, daily = [], []
        for day in days:
            if self.family == 'S1' and day.expected <= 0:
                daily.append({'day': day.date, 'status': 'NOT_EVALUATED', 'reason': 'prior-session VIX unavailable'})
                continue
            if self.family == 'S1' and day.index_of('15:10') is None:
                daily.append({'day': day.date, 'status': 'NOT_EVALUATED', 'reason': 'hard-exit candle missing'})
                continue
            trade = RULES[self.family](day)
            if not isinstance(trade, dict):
                daily.append({'day': day.date, 'status': 'NO_SIGNAL', 'reason': trade or 'no qualifying breakout/exit',
                              'data_quality_caveat': bool(data[day.date]['bad'])})
                continue
            trade = dict(trade)
            reasons = qualify(day, trade, data, quality, warmup)
            trade.update(qualification_reasons=reasons, incomplete=bool(reasons),
                         entry_known_at=(datetime.fromisoformat(day.date+'T'+trade['time']).replace(tzinfo=IST)+timedelta(minutes=5)).isoformat() if trade.get('time') else None)
            records.append(trade)
            daily.append({'day': day.date, 'status': 'QUARANTINED' if reasons else 'QUALIFIED_SIMULATION',
                          'reason': '; '.join(reasons), 'trade': trade})
        summary = _summarise(records, self.family)
        qualified = [t for t in records if not t['incomplete']]
        stressed = [dict(t, net=t['net']-screen.FRICTION_POINTS,
                         R=(t['net']-screen.FRICTION_POINTS)/t['risk']) for t in qualified]
        stress = _summarise(stressed, 'same entries; doubled fixed friction')
        self.evidence = {'daily': daily, 'summary': summary, 'stress': stress, 'warmup': warmup,
                         'quality': quality, 'tests': self.tests, 'limitations': LIMITS}
        ci = summary.get('net_ci95') or [None, None]
        return BacktestResult(dataset=hypothesis.required_data[0], data_availability=DataAvailability.REAL_RECORDED,
            training_period='NONE: frozen existing rules, no fitting', validation_period=hypothesis.validation_period,
            test_period=hypothesis.test_period, sample_size=len(qualified), independent_weeks=summary.get('weeks', 0),
            metrics={'mean_net': summary.get('mean_net_points'), 'total_net_points': summary.get('total_net_points'),
                     'confidence_interval_low': ci[0], 'confidence_interval_high': ci[1]},
            cost_sensitivity={'double_friction_mean_net': stress.get('mean_net_points')},
            complete_path_fraction=len(qualified)/len(records) if records else None,
            code_version=self.fingerprint, input_fingerprint=self.fingerprint, tests_passed=self.tests['returncode']==0,
            limitations=LIMITS, baseline_metrics={'no_trade_net_points': 0},
            final_holdout_locked=False, final_holdout_access_count=1)

    def stress_test(self, hypothesis, result):
        value = result.cost_sensitivity['double_friction_mean_net']
        return value is not None and math.isfinite(value)

    def report_sections(self):
        return self.evidence


def make_hypothesis(run_id, family, start, end):
    experiment = run_id + '-' + family
    original = s1_hypothesis(experiment) if family == 'S1' else _hypothesis(experiment, family, FAMILIES[family])
    return replace(original, required_data=('local_recorded_sessions',), data_availability=DataAvailability.REAL_RECORDED,
        research_question='How did the frozen rule behave on the already reviewed recent sessions?',
        training_period='NONE: no fitting', validation_period=f'{start}..{end} exploratory recorded sessions',
        test_period=f'{start}..{end} now explicitly inspected; NOT a pristine locked holdout',
        contract_selection='NOT RUN: underlying index points only; no option fills or repricing',
        transaction_cost_model='Existing index proxy: 4 points fixed plus 5 points per hour; double fixed friction stress',
        post_hoc=True, parameters={**original.parameters, 'review_start': start, 'review_end': end,
                                  'rule_changed': False, 'promotion_allowed': False})


def run(start, end, data_root=ROOT/'data', research_root=ROOT/'research'):
    if date.fromisoformat(start) > date.fromisoformat(end) or date.fromisoformat(end) >= datetime.now(IST).date():
        raise ValueError('select an ordered interval ending before today')
    research_root.mkdir(parents=True, exist_ok=True)
    lock = SessionLock(research_root/'recent_sessions.lock')
    if not lock.acquire():
        raise RuntimeError('another recent-session research run owns the lock')
    status_path = research_root/'recent_sessions_status.json'
    try:
        bundle = load_sessions(data_root, start, end)
        code_paths = [Path(__file__), ROOT/'research/screen.py', ROOT/'research/screen_round4.py',
                      ROOT/'research/lab/orchestrator.py', ROOT/'research/lab/contracts.py',
                      ROOT/'research/lab/tournament.py', ROOT/'research/evaluate.py', ROOT/'tests/test_recent_sessions.py',
                      ROOT/'research/lab/checkpoint_b.py', ROOT/'research/lab/adapters.py', ROOT/'research/lab/registry.py',
                      ROOT/'tests/test_research_tournament.py', ROOT/'tests/test_research_lab_adapter.py']
        hashes = {str(p.resolve()): digest(p) for p in code_paths}
        manifest = {'start': start, 'through': end, 'source_hashes': bundle[3], 'code_hashes': hashes,
                    'classification': 'EXPLORATORY_RECENT_RECORDED', 'future_data_accessed': False,
                    'holdout_note': 'User-authorized review exposes selected dates; no independent holdout claim.',
                    'limits': LIMITS}
        fp = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        run_id = 'RECENT-'+end.replace('-', '')+'-'+fp[:12]
        directory = research_root/'recent_sessions'/run_id
        final = directory/'report.json'
        if final.exists():
            report = json.loads(final.read_text(encoding='utf-8'))
            atomic_json(status_path, {'state': 'COMPLETE', 'through': end, 'run_id': run_id, 'artifact': str(final), 'families': report['families']})
            return report
        directory.mkdir(parents=True, exist_ok=True)
        write_immutable_json(directory, 'manifest.json', manifest)
        hypotheses = {f: make_hypothesis(run_id, f, start, end) for f in RULES}
        for f, h in hypotheses.items():
            write_immutable_json(directory/'registered_hypotheses', f+'.json', h.to_dict())
        atomic_json(status_path, {'state': 'RUNNING', 'through': end, 'run_id': run_id})
        completed = subprocess.run([sys.executable, '-m', 'pytest', '-q', 'tests/test_recent_sessions.py',
                    'tests/test_research_tournament.py', 'tests/test_research_lab_adapter.py'], cwd=ROOT,
                    capture_output=True, text=True, timeout=120)
        tests = {'returncode': completed.returncode, 'output': completed.stdout[-3000:], 'errors': completed.stderr[-1000:]}
        write_immutable_json(directory, 'tests.json', tests)
        if completed.returncode:
            raise RuntimeError('research validation failed; no experiments executed')
        registry = research_root/'experiments/registry_recent.csv'
        orchestrator = BoundedResearchOrchestrator(registry_path=registry, artifact_root=directory)
        families = []
        history = sum((read_records(research_root/'experiments'/n) for n in
                       ('registry.csv', 'registry_checkpoint_c.csv', 'registry_recent.csv')), [])
        for family, hypothesis in hypotheses.items():
            existing = next((r for r in history if r['experiment_id']==hypothesis.experiment_id), None)
            if existing:
                artifact = json.loads(Path(existing['artifact_path']).read_text(encoding='utf-8'))
                evidence, decision = artifact['adapter_evidence'], existing['decision']
            else:
                ResearchDirector().authorize(hypothesis, sum(r['strategy_id']==family for r in history))
                adapter = RecentAdapter(family, bundle, fp, tests)
                result = orchestrator.run_and_record(hypothesis, adapter=adapter, timestamp=datetime.now(IST))
                evidence, decision = adapter.evidence, result.record.decision.value
            families.append({'family': family, 'decision': decision, **evidence})
        if any(digest(Path(p))!=h for p, h in {**bundle[3], **hashes}.items()):
            raise RuntimeError('input or code changed during evaluation; report not finalized')
        report = {'run_id': run_id, 'state': 'COMPLETE', 'start': start, 'through': end,
                  'sessions': sorted(bundle[2]), 'families': families, 'quality': bundle[2], 'manifest': manifest,
                  'tests': tests, 'generated_at': datetime.now(IST).isoformat(), 'promotion_allowed': False}
        write_immutable_json(directory, 'report.json', report)
        lines = [f'# Recent-session research through {end}', '', 'Exploratory frozen-rule evaluation; index points only.',
                 'No training, live rule changes, option fills or automatic promotion.', '',
                 '| Rule | Qualified trades | Quarantined trades | Net index points | Decision |',
                 '|---|---:|---:|---:|---|']
        for f in families:
            s=f['summary']
            lines.append(f"| {f['family']} | {s['complete_trades']} | {s['trades']-s['complete_trades']} | {s.get('total_net_points', 'n/a')} | {f['decision']} |")
        lines += ['', '## Daily outcomes', '']
        for f in families:
            lines.append('### '+f['family'])
            for item in f['daily']:
                t=item.get('trade', {})
                lines.append(f"- {item['day']}: {item['status']}; {item['reason']}; "
                             f"entry {t.get('time', '-')}, exit {t.get('exit_time', '-')}, net points {t.get('net', 'n/a')}")
        lines += ['', '## Limits', '', *['- '+s for s in LIMITS], '',
                  'Quarantined raw point outcomes above are excluded from qualified totals.',
                  'Prior-session VIX is unavailable for the first session; S1 is not evaluated there.',
                  'See report.json for source hashes, per-session gaps, test evidence and stress results.']
        (directory/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
        atomic_json(status_path, {'state': 'COMPLETE', 'through': end, 'run_id': run_id,
                                  'artifact': str(final), 'families': families})
        return report
    except Exception as error:
        atomic_json(status_path, {'state': 'FAILED', 'through': end, 'error': type(error).__name__})
        raise
    finally:
        lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--from', dest='start', default='2026-10-08')
    parser.add_argument('--through', required=True)
    args = parser.parse_args()
    report = run(args.start, args.through)
    print(json.dumps({'run_id': report['run_id'], 'sessions': report['sessions'],
                      'families': [{k:f[k] for k in ('family','decision','summary')} for f in report['families']]}, indent=2))


if __name__ == '__main__':
    main()
