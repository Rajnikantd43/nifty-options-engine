from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.alerts.manager import AlertManager
from app.analysis import ai_analyzer
from app.config.settings import AIConfig, AlertConfig, Settings
from app.market_data.data_health import HealthMonitor
from app.market_data.models import AIDecision, Candidate, Tick
from app.utils.runtime_status import CallBudget, write_status
from tests.conftest import ist
from tests.test_ai import signal
from tests.test_storage import healthy_args


def test_required_ai_cannot_fall_back_when_budget_exhausted():
    settings = Settings(ai=AIConfig(enabled=True, required=True, provider='openai', openai_api_key='fake'))
    candidate, _ = ai_analyzer.apply(signal(), AIDecision(available=False), settings)
    assert candidate is Candidate.NO_TRADE


def test_required_email_outage_is_not_masked_by_console():
    console = Mock(name='console_notifier')
    console.name = 'console'
    console.configured.return_value = console.healthy.return_value = True
    email = Mock(name='email_notifier')
    email.name = 'email'
    email.configured.return_value = True
    email.healthy.return_value = False
    email.last_error = 'SMTPAuthenticationError'
    manager = AlertManager(Settings(alerts=AlertConfig(require_remote=True)), [console, email])
    assert not manager.healthy()


def test_required_integrations_gate_health():
    monitor = HealthMonitor(Settings(ai=AIConfig(required=True), alerts=AlertConfig(require_remote=True)))
    monitor.ai_available = monitor.alerts_healthy = False
    report = monitor.report(**healthy_args())
    assert not report.may_signal
    assert any('AI' in reason for reason in report.blocking_reasons)
    assert any('remote' in reason for reason in report.blocking_reasons)


def test_ai_budget_survives_restart_and_rejects_corruption(tmp_path):
    path = tmp_path / 'usage.json'
    first = CallBudget(path)
    first.reserve()
    second = CallBudget(path)
    assert second.count == 1
    second.reserve()
    assert CallBudget(path).count == 2
    path.write_text('{"calls": -1}')
    with pytest.raises(ValueError):
        CallBudget(path)


def test_failed_usage_persistence_prevents_provider_call():
    config = AIConfig(enabled=True, provider='openai', openai_api_key='fake')
    transport = Mock()
    analyzer = ai_analyzer.LLMAnalyzer(config, transport)
    analyzer.before_call = Mock(side_effect=OSError('disk full'))
    from tests.test_ai import snapshot
    result = analyzer.analyse(snapshot(), signal())
    assert not result.raw_valid
    transport.assert_not_called()


def test_late_tick_cannot_reopen_sealed_bar():
    from app.market_data.candle_builder import CandleBuilder
    builder = CandleBuilder('K', 5)
    builder.add_tick(Tick('K', ist(9, 15), 100))
    builder.close_due(ist(9, 20, 3))
    builder.add_tick(Tick('K', ist(9, 19), 900))
    assert builder.forming is None
    assert len(builder.closed_candles) == 1
    assert builder.last_closed.close == 100


def test_status_replacement_is_valid_json_without_temporary_file(tmp_path):
    import json
    path = tmp_path / 'runtime_status.json'
    write_status(path, {'running': True})
    write_status(path, {'running': False})
    assert json.loads(path.read_text()) == {'running': False}
    assert not path.with_suffix('.tmp').exists()


def test_replay_orders_same_second_shutdown_after_entry(tmp_path):
    from datetime import timedelta
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    from app.replay.replay_engine import ReplayEngine
    engine, _, journal = make_engine(tmp_path)
    inputs = inputs_for(uptrend_candles())
    inputs.now = inputs.now.replace(microsecond=123456)
    entry = engine.run_cycle(inputs)
    assert engine.position is not None
    entry_price = engine.position.entry_premium
    close = engine.force_close(entry.snapshot, premium_override=entry_price - 1)
    assert close.position.total_pnl < 0
    later = inputs_for(uptrend_candles(), now=inputs.now + timedelta(minutes=5))
    following = engine.run_cycle(later)
    replay = ReplayEngine(engine.settings, journal.store.day).run()
    assert [r.decision for r in replay.cycles] == [entry.decision, following.decision]
    assert replay.cycles[0].position.closed_at is not None
    assert replay.cycles[0].position.exit_premium == entry_price - 1
