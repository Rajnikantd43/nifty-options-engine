"""Task Scheduler entry point. No credentials in command lines or task XML."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _record_exit(root, day, returncode):
    """9 Nov: the engine watchdog relaunches only after a non-zero exit (crash or failed
    start); a clean end or a deliberate stop exits 0 and stays stopped."""
    from app.utils.durable_artifacts import atomic_json
    from app.utils.time_utils import now_ist
    try:
        atomic_json(root / day.isoformat() / 'engine_exit.json',
                    {'returncode': returncode, 'at': now_ist().isoformat()})
    except OSError:
        pass


def run():
    import subprocess
    from app.config.settings import load_settings
    from app.broker.upstox import UpstoxClient
    from app.market_data.session import MarketCalendar
    from app.utils.time_utils import now_ist
    from app.utils.session_lock import SessionLock
    from app.alerts.manager import AlertManager

    settings = load_settings()
    now = now_ist()
    # Normal NSE daytime schedule. Special evening sessions require manual start.
    if not 9 <= now.hour < 16:
        return 0
    root = settings.storage.data_path()
    root.mkdir(parents=True, exist_ok=True)
    lock = SessionLock(root / 'SCHEDULED.lock')
    if not lock.acquire():
        return 0
    try:
        # A manual live session owns this lock already. Never start a duplicate.
        live_lock = SessionLock(root / 'RUNNING.lock')
        if not live_lock.acquire():
            return 0
        live_lock.release()
        client = UpstoxClient(settings)
        try:
            window = MarketCalendar(settings, client).window(now.date())
            if 'unavailable' in window.source:
                raise RuntimeError('Calendar unavailable')
            if not window.is_trading_day or now >= window.close_at:
                return 0
        finally:
            client.session.close()
        log_dir = settings.storage.log_path()
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / f'scheduled-{now.date()}.log').open('a', encoding='utf-8') as log:
            # 11 Nov 2026: the redirected child writes UTF-8 (the log is opened as UTF-8);
            # a cp1252 child crashed on unencodable text such as the rupee sign.
            result = subprocess.run([sys.executable, '-u', str(ROOT / 'main.py'),
                                     '--mode', 'paper-live'], cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT,
                                    env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        _record_exit(root, now.date(), result.returncode)
        if result.returncode == 0:
            # main._paper_live owns the shared manual/scheduled post-session hook.
            # Do not consume a second report retry here for the same shutdown.
            return 0
    except Exception as error:
        print('Scheduled startup failed: ' + type(error).__name__)
        _record_exit(root, now.date(), -1)      # failed before or around the engine: retried
    finally:
        lock.release()

    # Alert once per day; Task Scheduler retries so renewal can recover startup.
    marker = root / f'scheduled-start-failure-{now.date()}.txt'
    if not marker.exists():
        manager = AlertManager(settings)
        try:
            manager.notify('[PAPER] NIFTY scheduled startup needs attention',
                'The daily paper analyzer could not start. Check the scheduled log. '
                'The normal Upstox token expires daily; renew it locally with '
                'main.py login --listen --open-browser. Also check network/API billing. '
                'No real orders are placed. Startup will retry automatically.')
            if any(r.channel == 'email' and r.delivered for r in manager.deliveries):
                marker.write_text('Startup failure email accepted.\n', encoding='utf-8')
        finally:
            manager.close()
    return 1


if __name__ == '__main__':
    raise SystemExit(run())
