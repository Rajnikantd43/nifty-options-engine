"""Safety invariants: orders confined to app/live, no secrets in logs, no network in tests, CLI modes.

These are the assertions that protect the properties most easily broken by a
future well-meaning edit.
"""

import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest

import main
from app.config.settings import (
    AIConfig, AlertConfig, ConfigurationError, LiveConfig, Settings, StorageConfig,
)
from app.utils.logging import RedactingFilter, configure_logging, secret_literals


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"


def source_files() -> list[Path]:
    return sorted(APP.rglob("*.py")) + [ROOT / "main.py"]


# ------------------------------------------------- no order-placement code

# Upstox order endpoints and SDK call names. Owner decision 7 Nov 2026: real
# orders exist, but only in the one order client, which only the live executor
# builds and only with PAPER_MODE=false. Anywhere else they are still a defect.
ORDER_CLIENT = "app/live/orders.py"
ORDER_PATTERNS = (
    r"/order/place",
    r"/order/modify",
    r"/order/cancel",
    r"place_order",
    r"modify_order",
    r"cancel_order",
    r"OrderApi",
    r"PlaceOrderRequest",
    r"/v2/order",
    r"/v3/order",
)


@pytest.mark.parametrize("pattern", ORDER_PATTERNS)
def test_order_endpoints_exist_only_in_the_order_client(pattern):
    expression = re.compile(pattern)
    offenders = []
    for path in source_files():
        text = path.read_text(encoding="utf-8")
        if expression.search(text) and path.relative_to(ROOT).as_posix() != ORDER_CLIENT:
            offenders.append(path.relative_to(ROOT).as_posix())
    assert offenders == [], f"order-placement reference {pattern} found in {offenders}"


def test_only_the_live_executor_imports_the_order_client():
    importers = [path.relative_to(ROOT).as_posix() for path in source_files()
                 if re.search(r"app\.live\.orders|from app\.live import orders|UpstoxOrderClient",
                              path.read_text(encoding="utf-8"))]
    assert sorted(importers) == ["app/live/executor.py", ORDER_CLIENT]


def test_paper_mode_can_never_send_an_order():
    """7 Nov: PAPER_MODE=true runs the mirror as a dry run. Its client may only
    reach the broker's read endpoints; place/modify/cancel are simulated."""
    import inspect
    from app.live import executor
    assert Settings().live.paper_mode is True
    from datetime import date
    built = executor.build(Settings(), lambda subject, body: None, date(2026, 11, 9))
    assert built.dry and isinstance(built.orders, executor.DryRunOrders)
    source = inspect.getsource(executor.DryRunOrders)
    for forbidden in ("real.place", "real.modify", "real.cancel", "real._call", "real.session"):
        assert forbidden not in source, forbidden
    assert set(re.findall(r"self\.real\.(\w+)", source)) == {"registered_ips", "available_funds", "positions"}


def test_the_upstox_client_exposes_no_order_methods():
    from app.broker.upstox import UpstoxClient

    names = [name for name in dir(UpstoxClient) if not name.startswith("_")]
    for name in names:
        assert "order" not in name.lower(), name
        assert "trade" not in name.lower() or name == "market_timings", name


def test_live_trading_cannot_be_enabled():
    with pytest.raises(ConfigurationError):
        Settings(enable_live_trading=True)


def test_market_data_feed_v2_is_not_implemented():
    """V2 is discontinued; only V3 may appear."""
    for path in source_files():
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            # Ignore comments that explain the V2/V3 decision.
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("*"):
                continue
            assert "/v2/feed/market-data-feed" not in line, path.name


def test_the_feed_uses_the_v3_endpoints():
    from app.broker.upstox import BASE_URL_V3, UpstoxClient

    assert BASE_URL_V3 == "https://api.upstox.com/v3"
    source = (APP / "broker" / "upstox.py").read_text(encoding="utf-8")
    assert "/feed/market-data-feed/authorize" in source
    assert "base=BASE_URL_V3" in source


def test_no_hard_coded_expiry_dates_in_source():
    """Expiries are discovered. A literal expiry would silently go stale."""
    # A YYYY-MM-DD literal that looks like a real NSE expiry.
    expression = re.compile(r"[\"'](20\d\d-\d\d-\d\d)[\"']")
    offenders = []
    for path in source_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if expression.search(line) and "example" not in line.lower():
                offenders.append(f"{path.name}:{number}")
    assert offenders == [], f"hard-coded date literals: {offenders}"


# ------------------------------------------------------------ secret hygiene

SECRETS = ("super-secret-api-key", "tok_live_abcdef1234567890",
           "botsecretvalue", "smtp-pa55word", "sk-ant-not-a-real-key")


def test_the_redaction_filter_removes_known_secret_values():
    redactor = RedactingFilter(SECRETS)
    record = logging.LogRecord("x", logging.INFO, __file__, 1,
                               "token=%s", ("tok_live_abcdef1234567890",), None)
    redactor.filter(record)
    assert "tok_live_abcdef1234567890" not in record.getMessage()
    assert "<redacted>" in record.getMessage()


@pytest.mark.parametrize("message,secret", [
    ("Authorization: Bearer tok_live_abcdef1234567890", "tok_live_abcdef1234567890"),
    ("code=9355b100-25cf-4fa7-b038-06d27ddb4823", "9355b100"),
    ("client_secret=fake0secret0value", "fake0secret0value"),
    ("access_token: abcdef1234567890", "abcdef1234567890"),
    ("password=smtp-pa55word", "smtp-pa55word"),
    ("https://api.telegram.org/bot123456:AAHsecretvalue/sendMessage", "AAHsecretvalue"),
])
def test_the_redaction_filter_catches_credential_patterns(message, secret):
    redactor = RedactingFilter(())
    record = logging.LogRecord("x", logging.INFO, __file__, 1, message, (), None)
    redactor.filter(record)
    assert secret not in record.getMessage(), record.getMessage()


def test_the_feed_url_with_its_auth_code_is_redacted():
    """The V3 wss URL embeds a single-use code; it must never reach a log file."""
    url = ("wss://wsfeeder.upstox.com/market-data-feeder/v3/upstox-developer-api/"
           "feeds?requestId=2f646f57-a097-4402-bb36-c44085c5f8e7"
           "&code=9355b100-25cf-4fa7-b038-06d27ddb4823")
    redactor = RedactingFilter(())
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "connecting to %s",
                               (url,), None)
    redactor.filter(record)
    assert "9355b100" not in record.getMessage()
    assert "2f646f57" not in record.getMessage()


def test_secret_literals_collects_every_configured_secret():
    settings = Settings(
        upstox_api_secret="s1", upstox_access_token="s2",
        alerts=AlertConfig(telegram_bot_token="s3", smtp_password="s4"),
        ai=AIConfig(anthropic_api_key="s5", openai_api_key="s6"),
        live=LiveConfig(order_proxy_url="s7"))
    assert set(secret_literals(settings)) == {"s1", "s2", "s3", "s4", "s5", "s6", "s7"}


def test_configured_logging_redacts_through_to_the_file(tmp_path):
    settings = Settings(
        upstox_access_token="tok_live_abcdef1234567890",
        storage=StorageConfig(data_dir=str(tmp_path / "data"),
                              log_dir=str(tmp_path / "logs")))
    logger = configure_logging(settings, console=False)
    logger.error("leaking the token %s in an error", settings.upstox_access_token)
    for handler in logging.getLogger().handlers:
        handler.flush()

    log_file = tmp_path / "logs" / "app.log"
    assert log_file.exists()
    text = log_file.read_text(encoding="utf-8")
    assert "tok_live_abcdef1234567890" not in text
    assert "<redacted>" in text

    logging.getLogger().handlers.clear()


def test_settings_repr_never_exposes_a_credential():
    settings = Settings(
        upstox_api_key="key-value", upstox_api_secret="secret-value",
        upstox_access_token="token-value", upstox_redirect_uri="uri-value",
        alerts=AlertConfig(telegram_bot_token="bot-value", smtp_password="pw-value"),
        ai=AIConfig(anthropic_api_key="anthropic-value"))
    text = repr(settings)
    for secret in ("secret-value", "token-value", "bot-value", "pw-value",
                   "anthropic-value", "key-value"):
        assert secret not in text


def test_the_redacted_snapshot_reports_set_or_unset_only():
    settings = Settings(upstox_access_token="token-value")
    snapshot = settings.redacted()
    assert snapshot["upstox_access_token"] == "SET"
    assert snapshot["upstox_api_secret"] == "UNSET"
    assert snapshot["alerts"]["telegram_bot_token"] == "UNSET"
    assert "token-value" not in repr(snapshot)


def test_no_credential_shaped_literals_in_the_source_tree():
    """Guards against a secret being pasted into a module."""
    patterns = (
        re.compile(r"(?i)\b(api_?secret|access_?token|bot_?token|smtp_password)"
                   r"\s*=\s*[\"'][A-Za-z0-9._\-]{12,}[\"']"),
        re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"),
    )
    offenders = []
    for path in source_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for pattern in patterns:
                if pattern.search(line):
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}:{number}")
    assert offenders == []


def test_the_example_env_holds_no_values_for_secret_keys():
    secret_keys = ("UPSTOX_API_KEY", "UPSTOX_API_SECRET", "UPSTOX_ACCESS_TOKEN",
                   "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_PASSWORD",
                   "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for line in text.splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        key, _, value = line.partition("=")
        if key.strip() in secret_keys:
            assert value.strip() == "", f"{key} has a value in .env.example"


def test_gitignore_protects_the_local_env_and_runtime_data():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    entries = {line.strip() for line in text}
    for required in (".env", ".env.*", "!.env.example", "logs/", "data/"):
        assert required in entries, required


# ------------------------------------------------------------------ no network

def test_no_test_module_makes_a_real_network_call():
    """The suite must run without market access."""
    forbidden = ("requests.get(", "requests.post(", "urlopen",
                 "socket.create_connection")
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue        # this module names the patterns it looks for
        text = path.read_text(encoding="utf-8")
        for pattern in forbidden:
            assert pattern not in text, f"{path.name} contains {pattern}"


def test_the_upstox_client_never_sends_without_a_session(monkeypatch):
    """A missing token short-circuits before any request is attempted."""
    from unittest.mock import Mock
    from app.broker.upstox import BrokerAuthError, UpstoxClient

    session = Mock()
    client = UpstoxClient(Settings(), session)
    with pytest.raises(BrokerAuthError):
        client.feed_authorize()
    session.request.assert_not_called()


# ------------------------------------------------------------------- CLI modes

def run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "main.py", *args],
        cwd=ROOT, capture_output=True, text=True, timeout=120)


def test_startup_is_offline_and_succeeds():
    result = run_cli([])
    assert result.returncode == 0, result.stderr
    assert "ENABLE_LIVE_TRADING=False" in result.stdout
    assert "No API calls were made" in result.stdout


def test_help_lists_every_mode():
    result = run_cli(["--help"])
    assert result.returncode == 0
    for expected in ("startup", "login", "check-connection", "replay", "report",
                     "dry-run", "paper-live"):
        assert expected in result.stdout


def test_the_help_text_states_when_real_orders_are_placed():
    result = run_cli(["--help"])
    assert "PAPER_MODE=false" in result.stdout and "No real orders" in result.stdout


def test_replay_without_a_date_is_rejected():
    result = run_cli(["replay"])
    assert result.returncode == 1
    assert "--date" in result.stderr


def test_replay_with_a_malformed_date_is_rejected():
    result = run_cli(["replay", "--date", "28-09-2026"])
    assert result.returncode == 1
    assert "YYYY-MM-DD" in result.stderr


def test_replay_of_an_unknown_date_reports_it():
    result = run_cli(["replay", "--date", "1999-01-04"])
    assert result.returncode == 1
    assert "No saved data" in result.stderr


def test_report_for_a_day_with_no_data_reports_it():
    result = run_cli(["report", "--date", "1999-01-04"])
    assert result.returncode == 1
    assert "No data directory" in result.stderr


def test_an_unknown_command_is_rejected():
    result = run_cli(["not-a-command"])
    assert result.returncode == 2


def test_an_invalid_configuration_is_reported_without_echoing_values(tmp_path,
                                                                    monkeypatch):
    """A bad value must be named, but never printed."""
    env = {"LOG_LEVEL": "VERBOSE"}
    from app.config.settings import load_settings
    with pytest.raises(ConfigurationError) as error:
        load_settings(tmp_path / "missing.env", env)
    assert "LOG_LEVEL" in str(error.value)
    assert "VERBOSE" not in str(error.value)


def test_main_returns_an_error_code_for_a_bad_configuration(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    assert main.main([]) == 1


def test_main_is_importable_without_side_effects():
    """Importing main must not start a session or touch the network."""
    assert callable(main.main)
