"""NIFTY 50 options analysis system.

Modes:
    python main.py startup                  offline configuration check
    python main.py login                    interactive Upstox OAuth
    python main.py check-connection         read-only profile verification
    python main.py --mode dry-run           validate everything, no alerts
    python main.py --mode paper-live        live data, real alerts, simulated trades
    python main.py replay --date YYYY-MM-DD replay a saved session
    python main.py report --date YYYY-MM-DD rebuild a daily summary
    python main.py setup-alerts --token      configure Telegram/email, hidden prompt
    python main.py setup-ai --token          configure the Anthropic AI layer

THIS BUILD NEVER PLACES AN ORDER. ENABLE_LIVE_TRADING must be False, and there
is no order-placement code in the repository to enable.
"""

import argparse
import logging
import sys
from datetime import date


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="NIFTY 50 options analysis, alerting and paper trading.",
        epilog="No real orders are placed in paper mode (the default). With PAPER_MODE=false "
               "the paper engine's entries and exits are sent to Upstox as real orders.")
    parser.add_argument(
        "command", nargs="?", default="startup",
        choices=["startup", "login", "check-connection", "run", "replay", "report",
                 "setup-alerts", "setup-ai"],
        help="What to do. Default: startup.")
    parser.add_argument(
        "--mode", choices=["dry-run", "paper-live"], default=None,
        help="dry-run validates configuration and connectivity without alerting; "
             "paper-live runs the real analysis session.")
    parser.add_argument("--date", default=None,
                        help="Trading date for replay/report, as YYYY-MM-DD.")
    parser.add_argument("--verbose", action="store_true",
                        help="Print each replay cycle as it is evaluated.")
    parser.add_argument("--max-cycles", type=int, default=None,
                        help="Stop after this many analysis cycles. For smoke tests.")
    parser.add_argument("--listen", action="store_true",
                        help="For login: capture the OAuth callback on a local "
                             "one-shot server instead of pasting it. Requires a "
                             "loopback redirect URI.")
    parser.add_argument("--timeout", type=float, default=300.0,
                        help="Seconds to wait for the OAuth callback with --listen.")
    parser.add_argument("--open-browser", action="store_true",
                        help="For login --listen: open Upstox without printing the login URL.")
    parser.add_argument("--token", action="store_true",
                        help="For setup-alerts / setup-ai: prompt for whichever "
                             "secret is missing (Telegram bot token, SMTP "
                             "password, Anthropic API key) with a hidden input. "
                             "Only use this by hand in a real terminal; it "
                             "blocks waiting for you to paste it.")
    return parser.parse_args(argv)


def _parse_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        print(f"Invalid date '{text}'. Use YYYY-MM-DD.", file=sys.stderr)
        return None


def _startup(settings) -> int:
    print("Configuration check passed.")
    print(f"Environment:       {settings.app_env}")
    print(f"Market timezone:   {settings.market_timezone}")
    print(f"Analysis interval: {settings.strategy.analysis_interval_minutes} minutes")
    print(f"Underlying:        {settings.instruments.underlying_key}")
    print(f"Volatility index:  {settings.instruments.vix_key}")
    print(f"Strike window:     ATM +/- {settings.instruments.atm_strikes_each_side}")
    print(f"Alert channels:    {', '.join(settings.alerts.channels)}")
    print(f"AI layer:          {'ENABLED' if settings.ai.is_active() else 'DISABLED'}")
    print(f"Paper capital:     {settings.risk.paper_capital:,.0f}")
    print(f"Data directory:    {settings.storage.data_path()}")
    print("ENABLE_LIVE_TRADING=False")
    print("Mode: analysis + alerts + paper trading only. No orders are submitted.")
    print("No API calls were made by this check.")
    return 0


def _auth_command(settings, command: str, listen: bool = False,
                  timeout: float = 300.0, open_browser: bool = False) -> int:
    from app.broker.auth import login, login_with_listener
    from app.broker.upstox import BrokerError, UpstoxClient

    try:
        if command == "login":
            if listen:
                login_with_listener(settings, timeout, open_browser=open_browser)
            else:
                login(settings)
        else:
            with UpstoxClient(settings) as client:
                client.check_connection()
            print("Connection check passed. Upstox account is active.")
            print("Read-only profile request completed. No orders submitted.")
    except BrokerError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Login cancelled.", file=sys.stderr)
        return 1
    except ValueError:
        print("Invalid login URL. Check the redirect and callback addresses.",
              file=sys.stderr)
        return 1
    return 0


def _dry_run(settings) -> int:
    """Validate configuration, connectivity and discovery. No alerts are sent."""
    from app.engine.runner import Runner

    runner = Runner(settings)
    try:
        report = runner.validate(connect_feed=False)
        print(report.render("DRY RUN - validation only, no alerts, no trades"))

        if not report.ok:
            # Without a working token the remaining probes would only repeat the
            # same failure, so they are skipped rather than logged repeatedly.
            for problem in report.fatal:
                print(f"FAILED: {problem}", file=sys.stderr)
            print("\nDry run FAILED. Fix the items above before paper-live.",
                  file=sys.stderr)
            return 1

        if runner.registry.expiry:
            print(f"Discovered expiry:   {runner.registry.expiry}")
            print(f"Contracts found:     {len(runner.registry.contracts)}")
            print(f"Strike step:         {runner.registry.strike_step}")
            print(f"Lot size:            {runner.registry.lot_size}")
        chain = runner.state.option_chain
        if chain is not None:
            print(f"Option chain:        {len(chain.strikes)} strikes, "
                  f"spot {chain.spot}")

        result = runner.loader.warm_up()
        print(f"Indicator warm-up:   {result.summary}")
        print(f"INDICATORS_READY={str(result.ready).lower()}")
        if not result.ready:
            report.fatal.append("Historical warm-up is insufficient; indicators are not ready")
        print(f"Calendar:            {runner.calendar.describe()}")

        for warning in report.warnings:
            print(f"Warning: {warning}")
        for problem in report.fatal:
            print(f"FAILED: {problem}", file=sys.stderr)

        if not report.ok:
            print("\nDry run FAILED. Fix the items above before paper-live.",
                  file=sys.stderr)
            return 1
        print("\nDry run passed. No alerts were sent and no trades were simulated.")
        return 0
    finally:
        runner.close()


def _paper_live(settings, max_cycles: int | None) -> int:
    from app.engine.runner import Runner

    runner = Runner(settings)
    try:
        report = runner.validate(connect_feed=True)
        print(report.render("PAPER ANALYSIS - real data, real alerts, "
                            + ("SIMULATED trades, NO real orders (dry-run mirror)" if settings.live.paper_mode
                               else "paper trades MIRRORED AS REAL ORDERS (PAPER_MODE=false)")))
        for warning in report.warnings:
            print(f"Warning: {warning}")
        if not report.ok:
            for problem in report.fatal:
                print(f"FAILED: {problem}", file=sys.stderr)
            print("\nMandatory components failed. Not starting.", file=sys.stderr)
            # U4 (8 Nov): no session will manage an open live position: close it first.
            runner.abandon_live("SESSION_NOT_STARTED: validation failed")
            return 1

        print("Press Ctrl+C to stop cleanly.\n")
        return runner.run(max_ticks=max_cycles)
    finally:
        runner.close()
        if getattr(runner, 'run_record', None):
            try:
                from research.evidence_jobs import run_pending
                from pathlib import Path
                run_pending(settings.storage.data_path(), Path(__file__).resolve().parent / 'research' / 'reports' / 'daily',
                            date.fromisoformat(runner.run_record['day']))
            except Exception as error:
                print('Post-session evidence deferred: ' + type(error).__name__, file=sys.stderr)
            # Independent bounded research still diagnoses sessions rejected by the
            # strict final-evidence gate. It never changes that gate or trading rules.
            try:
                from research.session_learning import after_session
                outcome = after_session(settings.storage.data_path(), runner.run_record['day'])
                print('Session research: ' + str(outcome), flush=True)
            except Exception as error:
                print('Session research deferred: ' + type(error).__name__, file=sys.stderr)


def _replay(settings, day: date, verbose: bool) -> int:
    from app.alerts.console import ConsoleNotifier
    from app.alerts.manager import AlertManager, AlertState
    from app.replay.replay_engine import ReplayEngine, available_days
    from app.reports import daily_report
    from app.storage.csv_store import CsvStore

    days = available_days(settings)
    if day not in days:
        print(f"No saved data for {day.isoformat()}.", file=sys.stderr)
        if days:
            print("Available dates: " + ", ".join(item.isoformat() for item in days),
                  file=sys.stderr)
        else:
            print(f"Nothing found under {settings.storage.data_path()}", file=sys.stderr)
        return 1

    # Replay is a batch job over hundreds of cycles, so per-cycle INFO logging
    # would bury the summary. The file handlers keep their full detail.
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler) and not hasattr(handler, "baseFilename"):
            handler.setLevel(logging.WARNING)

    # Replay writes nothing and alerts nowhere except a discarded console.
    alerts = AlertManager(settings, [ConsoleNotifier(_Discard())], AlertState())
    engine = ReplayEngine(settings, day, alerts=alerts, journal=None)
    result = engine.run(quiet=not verbose)

    for warning in result.warnings:
        print(f"Warning: {warning}")

    print(f"\nReplayed {day.isoformat()}: {result.candles_replayed} candles, "
          f"{result.chains_replayed} option chain reads")
    print("Decisions:")
    for name, count in sorted(result.decisions.items(), key=lambda item: -item[1]):
        print(f"  {name:<18}{count}")

    summary = daily_report.build(settings, CsvStore(settings, day))
    print("\nFor comparison, the recorded session's own summary:")
    print(daily_report.render(summary))
    print("Replay used the same indicator, structure, option, signal, risk and")
    print("exit engines as the live session. No separate strategy code exists.")
    return 0


def _setup_alerts(settings, prompt_for_token: bool) -> int:
    """Configure and verify the alert channels, then send a real test alert.

    Non-interactive by default: it never blocks on input, so an automated or
    redirected invocation always returns instead of hanging. Pass --token to
    opt into a hidden prompt for the bot token when run by hand in a real
    terminal; without it, the command only reports what is missing and how to
    supply it. `sys.stdin.isatty()` is deliberately not used to decide this —
    some environments report a terminal is attached when none actually is,
    which would hang a supposedly non-interactive run.
    """
    import getpass

    from app.alerts import setup

    prompt = getpass.getpass if prompt_for_token else None
    report = setup.run(settings, token_prompt=prompt)
    print(report.render())
    return 0 if report.ok else 1


def _setup_ai(settings, prompt_for_token: bool) -> int:
    """Configure the Anthropic AI layer and verify it with one real, tiny call.

    Same non-interactive-by-default design as _setup_alerts, and for the same
    reason: prompting must be strictly opt-in so an automated or redirected
    invocation can never hang.
    """
    import getpass

    from app.analysis import ai_setup

    prompt = getpass.getpass if prompt_for_token else None
    report = ai_setup.run(settings, key_prompt=prompt)
    print(report.render())
    return 0 if report.ok else 1


def _report(settings, day: date) -> int:
    from app.reports import daily_report
    from app.storage.csv_store import CsvStore

    store = CsvStore(settings, day)
    if not store.root.exists():
        print(f"No data directory for {day.isoformat()} at {store.root}",
              file=sys.stderr)
        return 1
    print(daily_report.render(daily_report.build(settings, store)))
    from app.reports import blocked_review
    print("\n" + blocked_review.render(blocked_review.write(settings, store)))
    return 0


class _Discard:
    """Swallows console output during replay so the summary stays readable."""

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        return None


def main(argv: list[str] | None = None) -> int:
    """Validate the setup, dispatch the command, and return a shell exit code."""
    if sys.version_info < (3, 11):
        print("Python 3.11 or newer is required.", file=sys.stderr)
        return 1

    try:
        from app.config.settings import ConfigurationError, load_settings
    except ModuleNotFoundError:
        print("Install dependencies: python -m pip install -r requirements.txt",
              file=sys.stderr)
        return 1

    try:
        settings = load_settings()
    except ConfigurationError as error:
        # The message names the offending variable but never echoes its value.
        print(f"Configuration error: {error}", file=sys.stderr)
        print("Compare .env with .env.example. Live trading must be False.",
              file=sys.stderr)
        return 1
    except OSError:
        print("Could not read .env. Check the file and its permissions.",
              file=sys.stderr)
        return 1

    args = _parse_args(argv)

    # When stdout is redirected to a file it is block-buffered, so the
    # operational cycle lines would sit in the buffer for minutes while the
    # logging handlers flushed normally. Line buffering keeps a redirected or
    # piped session readable in real time.
    # 11 Nov 2026: UTF-8 with errors replaced, so data-derived text (a rupee sign in a
    # news headline or AI reason) can never raise UnicodeEncodeError on a cp1252 stream.
    from app.utils.console import harden_console
    harden_console(line_buffering=True)

    try:
        from app.utils.logging import configure_logging
        configure_logging(settings)
    except Exception:
        logging.basicConfig(level=settings.log_level, format="%(levelname)s | %(message)s")

    if settings.enable_live_trading:
        # Unreachable: Settings rejects True. Kept as a visible final assertion.
        print("Live trading is not supported by this build.", file=sys.stderr)
        return 1

    if args.command == "startup" and args.mode is None:
        return _startup(settings)
    if args.command in ("login", "check-connection"):
        return _auth_command(settings, args.command, args.listen, args.timeout, args.open_browser)

    if args.command == "replay":
        day = _parse_date(args.date)
        if day is None:
            print("replay requires --date YYYY-MM-DD", file=sys.stderr)
            return 1
        return _replay(settings, day, args.verbose)

    if args.command == "setup-alerts":
        return _setup_alerts(settings, args.token)

    if args.command == "setup-ai":
        return _setup_ai(settings, args.token)

    if args.command == "report":
        from app.utils.time_utils import trading_date
        day = _parse_date(args.date) or trading_date()
        return _report(settings, day)

    mode = args.mode or "dry-run"
    try:
        if mode == "dry-run":
            return _dry_run(settings)
        return _paper_live(settings, args.max_cycles)
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
