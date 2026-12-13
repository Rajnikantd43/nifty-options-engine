import json
from datetime import datetime, timedelta, timezone
from app.utils.durable_artifacts import ShadowLedger, atomic_json
from research.forecast_scorecard import score
from research.evidence_jobs import run_pending, status


def test_interrupted_work_is_not_replayed(tmp_path):
    old = ShadowLedger(tmp_path, 'old')
    old.record('cycle1', 'RUNNING')
    old.record('cycle2', 'COMPLETE')
    ShadowLedger(tmp_path, 'new').interrupt_prior()
    assert json.loads((tmp_path/'old/cycle1.json').read_text())['state'] == 'INTERRUPTED'
    assert json.loads((tmp_path/'old/cycle2.json').read_text())['state'] == 'COMPLETE'


def test_exact_forecast_scoring_and_receipt_checks():
    issued = datetime(2026,10,14,10,tzinfo=timezone.utc)
    target = issued+timedelta(minutes=15)
    doc = dict(issued_at=issued.isoformat(), recorded_at=issued.isoformat(), prediction={'forecasts': [dict(target_time=target.isoformat(), horizon_minutes=15, lower=95, upper=105, point_forecast=100)]})
    assert score(doc, {target:[103]}, target)[0]['absolute_error'] == 3
    assert score(doc, {target:[103]}, issued)[0]['status'] == 'PENDING'
    assert score(doc, {target:[103,104]}, target)[0]['status'] == 'MISSING_OR_DUPLICATE_OUTCOME'
    doc['recorded_at'] = target.isoformat()
    assert score(doc, {target:[103]}, target)[0]['status'] == 'INVALID_RECEIPT'


def test_corrupt_job_does_not_block_other_jobs(tmp_path):
    atomic_json(tmp_path/'jobs/bad.json', {'day':'bad'})
    assert run_pending(tmp_path/'data', tmp_path)[0]['state'] == 'CORRUPT'


def test_shadow_bounded_drain_reports_incomplete(tmp_path):
    import threading
    from tests.test_shadow_agents import fixture
    from app.analysis.shadow_agents import ShadowMaster
    task, settings, now = fixture(tmp_path)
    master = ShadowMaster(settings, clock=lambda:now)
    release = threading.Event()
    master._thread = threading.Thread(target=lambda:release.wait(1), daemon=True)
    master._thread.start()
    try:
        assert master.close(timeout=0.001) is False
        assert master._status['shutdown_state'] == 'INCOMPLETE'
    finally:
        release.set()
        master._thread.join()
    assert master.close(timeout=0.001) is True


def test_manifest_blocks_incomplete_report(tmp_path):
    import pytest
    from tests.test_daily_evidence import final, DAY
    from research.daily_evidence import build
    final(tmp_path)
    atomic_json(tmp_path/'runs/run.json', dict(day=str(DAY), started_at='2026-10-13T09:05:00+05:30', state='CLOSED', shadow_state='INCOMPLETE'))
    with pytest.raises(ValueError, match='incomplete producers'):
        build(tmp_path, DAY)


def test_dashboard_exposes_failed_reports(tmp_path, monkeypatch):
    from scripts import agent_dashboard as dash
    monkeypatch.setattr(dash, 'ROOT', tmp_path)
    atomic_json(tmp_path/'research/reports/daily/jobs/2026-10-13.json', dict(day='2026-10-13', state='FAILED', attempts=3))
    assert dash.research_section()['daily_evidence']['failed'] == 1


def test_cleanup_failure_does_not_skip_other_services_or_lock(tmp_path):
    from types import SimpleNamespace
    from app.engine.runner import Runner
    called = []
    def failure():
        called.append('news')
        raise OSError('fixture failure')
    runner = object.__new__(Runner)
    runner.news = SimpleNamespace(close=failure)
    runner.gift = SimpleNamespace(close=lambda:called.append('gift'))
    runner.shadow_agents = SimpleNamespace(close=lambda:True)
    runner.orderflow = SimpleNamespace(close=lambda:False)
    runner.client = SimpleNamespace(session=SimpleNamespace(close=lambda:called.append('broker')))
    runner.release_lock = lambda:called.append('unlock')
    runner.run_manifest = tmp_path/'manifest.json'
    runner.run_record = {'run_id':'test'}
    runner.close()
    assert called == ['news','gift','broker','unlock']
    doc = json.loads(runner.run_manifest.read_text())
    assert doc['cleanup']['news'] == 'FAILED'
    assert doc['orderflow_state'] == 'INCOMPLETE'


def test_job_schema_errors_are_isolated(tmp_path):
    for name, doc in [('list', []), ('missing', {'day':'2026-10-13','attempts':0}),
                       ('bool', {'day':'2026-10-13','attempts':True,'state':'PENDING'})]:
        atomic_json(tmp_path/f'jobs/{name}.json', doc)
    assert len(run_pending(tmp_path/'data',tmp_path)) == 3


def test_summary_preserves_scheduled_cycle_before_intracycle_exit():
    from app.reports.daily_report import build, render
    from app.config.settings import Settings
    from datetime import date
    class Store:
        day = date(2026,10,13)
        def read(self, name):
            if name != 'signals.csv': return []
            return [dict(timestamp='2026-10-13T10:35:02+05:30', candle_start='2026-10-13T10:30:00+05:30', candidate='CALL_CANDIDATE', final_decision='HOLD'),
                    dict(timestamp='2026-10-13T10:38:57+05:30', candle_start='2026-10-13T10:30:00+05:30', candidate='NO_TRADE', final_decision='EXIT_ALERT')]
    summary = build(Settings(), Store())
    assert summary.analysis_cycles == 1 and summary.call_candidates == 1
    assert 'intracycle exit' in ' '.join(summary.notes)
    assert 'duplicate signal' not in ' '.join(summary.notes)
    assert 'Winning trades net:' in render(summary)
