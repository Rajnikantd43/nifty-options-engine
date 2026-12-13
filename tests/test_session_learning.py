"""Daily research is offline, bounded and never upgrades incomplete evidence."""
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.utils.session_lock import SessionLock
from research import session_learning as lab
from tests.test_recent_sessions import seed, write
from tests.test_research_tournament import make_day

DAY = '2026-10-08'
NOW = datetime.fromisoformat('2026-10-27T16:00:00+05:30')


def final(root, day=DAY, cleanup='DRAINED'):
    seed(root, day, warmup=day == DAY)
    write(root / day / 'system_events.csv', [{'timestamp': day + 'T15:40:00+05:30', 'event': 'session ended'}])
    path = root / 'runs' / (day + '.json')
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({'day': day, 'started_at': day + 'T09:05:00+05:30', 'state': 'CLOSED',
                               'shadow_state': 'DRAINED', 'orderflow_state': 'DRAINED',
                               'cleanup': {'live_safety': cleanup}}))


def test_new_cutoff_idempotency_and_partial_report_recovery(tmp_path):
    data, out = tmp_path / 'data', tmp_path / 'out'
    final(data)
    before = {str(p): lab.recent.digest(p) for p in data.rglob('*.csv')}
    first = lab.run(data, DAY, out, now=NOW)
    assert first['state'] == 'COMPLETE'
    report = Path(first['artifact']).with_suffix('.json')
    original = report.read_bytes()
    assert lab.run(data, DAY, out, now=NOW + timedelta(hours=1))['artifact'] == first['artifact']
    report.with_name('complete.json').unlink()  # crash after report, before completion
    lab.run(data, DAY, out, now=NOW + timedelta(hours=2))
    assert report.read_bytes() == original
    assert before == {str(p): lab.recent.digest(p) for p in data.rglob('*.csv')}
    assert not json.loads(original)['promotion_allowed']
    final(data, '2026-10-09')
    new = lab.run(data, '2026-10-09', out, now=NOW)
    assert new['through'] == '2026-10-09' and new['artifact'] != first['artifact']


def test_incomplete_session_remains_quarantined_not_silently_repaired(tmp_path):
    final(tmp_path / 'data', cleanup='INCOMPLETE')
    out = lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)
    doc = json.loads(Path(out['artifact']).with_suffix('.json').read_text())
    assert out['state'] == 'COMPLETE_WITH_QUARANTINE'
    assert doc['sessions'][DAY]['reasons'] == ['CLEANUP_LIVE_SAFETY_INCOMPLETE']
    assert all(f['qualified_trades'] == 0 for f in doc['families'])


def test_closed_session_missing_minute_candles_is_never_final(tmp_path):
    # Codex release review 30 Oct: the loader excluded it, so it must not read FINAL / COMPLETE.
    data = tmp_path / 'data'
    final(data)
    final(data, '2026-10-09')
    (data / '2026-10-09' / 'candles_1m.csv').unlink()
    out = lab.run(data, '2026-10-09', tmp_path / 'out', now=NOW)
    doc = json.loads(Path(out['artifact']).with_suffix('.json').read_text())
    assert 'PRICE_DATA_EXCLUDED' in doc['sessions']['2026-10-09']['reasons']
    assert out['state'] == 'COMPLETE_WITH_QUARANTINE'
    assert '| 2026-10-09 | PRICE_DATA_EXCLUDED' in Path(out['artifact']).read_text(encoding='utf-8')


def test_quarantined_trade_alone_makes_the_status_quarantined(tmp_path, monkeypatch):
    final(tmp_path / 'data')
    monkeypatch.setattr(lab, 'evaluate', lambda bundle, readiness: [
        {'family': 'X', 'decision': 'EXPLORATORY_ONLY', 'daily': [], 'qualified_trades': 0,
         'quarantined_trades': 1, 'net_index_points': None, 'double_fixed_cost_points': None}])
    out = lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)
    assert out['state'] == 'COMPLETE_WITH_QUARANTINE'


def test_qualified_trade_costs_and_incomplete_trade_exclusion():
    day = make_day((106, 108, 104.5, 107))
    bundle = ([day], {day.date: {'bad': set()}},
              {day.date: {'invalid_rows': 0, 'duplicate_slots': 0}}, {}, {'bars': 72})
    clean = next(f for f in lab.evaluate(bundle, {day.date: []}) if f['family'] == 'TC-A-RETEST')
    assert clean['qualified_trades'] == 1
    assert clean['double_fixed_cost_points'] == pytest.approx(clean['net_index_points'] - 4)
    assert clean['no_trade_baseline_points'] == 0
    dirty = next(f for f in lab.evaluate(bundle, {day.date: ['INCOMPLETE']}) if f['family'] == clean['family'])
    assert dirty['qualified_trades'] == 0 and dirty['quarantined_trades'] == 1
    assert dirty['net_index_points'] is None


def test_no_future_or_hidden_score_reads(tmp_path, monkeypatch):
    final(tmp_path / 'data')
    final(tmp_path / 'data', '2026-10-09')
    final(tmp_path / 'data', '2026-09-28')  # fixture-era directories are not real-session evidence
    original = lab.recent.rows
    def guard(path):
        assert '2026-10-09' not in str(path)
        assert '2026-09-28' not in str(path)
        assert 'vx1' not in str(path) and 'forward_dw' not in str(path)
        return original(path)
    monkeypatch.setattr(lab.recent, 'rows', guard)
    lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)
    with pytest.raises(ValueError, match='future cutoff'):
        lab.run(tmp_path / 'data', '2026-10-28', tmp_path / 'out', now=NOW)


def test_writer_lock_and_partial_session_defer(tmp_path):
    data, out = tmp_path / 'data', tmp_path / 'out'
    final(data)
    lock = SessionLock(data / 'RUNNING.lock')
    assert lock.acquire()
    try:
        with pytest.raises(RuntimeError, match='active trading'):
            lab.run(data, DAY, out, now=NOW)
    finally:
        lock.release()
    write(data / DAY / 'system_events.csv', [{'timestamp': DAY + 'T12:00:00+05:30', 'event': 'session ended'}])
    with pytest.raises(ValueError, match='not closed'):
        lab.run(data, DAY, out, now=NOW)


def test_changed_input_creates_version_and_corrupt_artifact_is_rejected(tmp_path):
    final(tmp_path / 'data')
    first = lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)
    write(tmp_path / 'data' / DAY / 'signals.csv', [{'timestamp': DAY + 'T10:00:00+05:30', 'final_decision': 'NO_TRADE'}])
    second = lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)
    assert first['artifact'] != second['artifact']
    Path(second['artifact']).with_suffix('.json').write_text('{}')
    with pytest.raises(ValueError, match='artifact changed'):
        lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)


def test_changed_inputs_during_evaluation_never_finalize(tmp_path, monkeypatch):
    final(tmp_path / 'data')
    original = lab.evaluate
    def mutate(*args):
        path = tmp_path / 'data' / DAY / 'candles_1m.csv'
        path.write_text(path.read_text() + '\n')
        return original(*args)
    monkeypatch.setattr(lab, 'evaluate', mutate)
    with pytest.raises(RuntimeError, match='inputs changed'):
        lab.run(tmp_path / 'data', DAY, tmp_path / 'out', now=NOW)
    assert not list((tmp_path / 'out').rglob('complete.json'))


def test_post_session_deadline_does_not_raise_into_engine(tmp_path, monkeypatch):
    def timed_out(*args, **kwargs):
        assert kwargs['timeout'] == 120
        raise lab.subprocess.TimeoutExpired(args[0], 120)
    monkeypatch.setattr(lab.subprocess, 'run', timed_out)
    monkeypatch.setattr(lab, 'OUTPUT', tmp_path)
    assert lab.after_session(tmp_path / 'data', DAY)['returncode'] == 124
    assert lab.status(tmp_path)['state'] == 'DEFERRED'


def test_warmup_accumulates_only_before_session(monkeypatch):
    from dataclasses import replace
    first = make_day((106, 108, 104.5, 107))
    first = replace(first, bars=first.bars * 20)
    second = replace(first, date='2026-10-09')
    seen = []
    monkeypatch.setattr(lab.recent, 'RULES', {'TEST': lambda day: {'net': 10}})
    def qualify(day, trade, data, quality, warmup):
        seen.append(warmup['bars'])
        return [] if warmup['bars'] >= 72 else ['insufficient warmup']
    monkeypatch.setattr(lab.recent, 'qualify', qualify)
    result = lab.evaluate(([first, second], {}, {}, {}, {'bars': 0}), {first.date: [], second.date: []})
    assert seen == [0, len(first.bars)]
    assert result[0]['daily'][0]['state'] == 'QUARANTINED'
    assert result[0]['daily'][1]['state'] == 'QUALIFIED_SIMULATION'


def test_main_hook_runs_after_close_even_if_strict_evidence_fails(monkeypatch, tmp_path):
    import main
    from app.config.settings import load_settings
    import app.engine.runner
    import research.evidence_jobs
    from dataclasses import replace
    settings = load_settings()
    settings = replace(settings, storage=replace(settings.storage, data_dir=str(tmp_path)))
    called = []
    runner = SimpleNamespace(run_record={'day': DAY},
        validate=lambda **kwargs: SimpleNamespace(ok=True, warnings=[], render=lambda _: ''),
        run=lambda **kwargs: 0, close=lambda: called.append('closed'))
    monkeypatch.setattr(app.engine.runner, 'Runner', lambda _: runner)
    def fail(*args):
        raise ValueError('incomplete producers')
    monkeypatch.setattr(research.evidence_jobs, 'run_pending', fail)
    monkeypatch.setattr(lab, 'after_session', lambda *args: called.append('research') or {'returncode': 0})
    assert main._paper_live(settings, max_cycles=1) == 0
    assert called == ['closed', 'research']


def test_dashboard_lineage_and_research_status(tmp_path, monkeypatch):
    import scripts.agent_dashboard as dash
    from app.config.settings import load_settings
    monkeypatch.setattr(dash, 'ROOT', tmp_path)
    lab.atomic_json(tmp_path / 'research/reports/session_learning/latest.json',
                    {'state': 'COMPLETE_WITH_QUARANTINE', 'through': DAY, 'findings': ['incomplete']})
    graph = dash.lineage(load_settings(), {'session': {'state': 'CLOSED'}, 'agents': []},
                         {'collector': {'state': 'CLOSED'}, 'sources': []})
    node = next(n for n in graph['research']['nodes'] if n['id'] == 'session_learning')
    assert node['state'] == 'COMPLETE_WITH_QUARANTINE'
    assert any(e['from'] == 'recorded_sessions' and e['to'] == 'session_learning' for e in graph['research']['edges'])
    assert dash.research_section()['session_learning']['through'] == DAY
