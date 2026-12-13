"""Alert-channel setup: `app/alerts/setup.py` and the `setup-alerts` CLI command.

Every external effect is injected — the token prompt, the `.env` writer, the
settings reload, the Telegram HTTP session, and the notifiers used for the test
send. No test in this file touches the real `.env`, the real Telegram API, or
blocks waiting for terminal input.

A real hang was found and fixed while building this: `sys.stdin.isatty()`
reports a terminal is attached in some non-interactive harnesses, which made an
earlier version of `main.py setup-alerts` block on `getpass.getpass()` forever.
The fix makes prompting strictly opt-in via `--token`, and a subprocess test
below asserts the no-flag path returns well inside a short timeout.
"""

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.alerts import setup as alert_setup
from app.alerts.base import BaseNotifier, DeliveryResult
from app.alerts.setup import TEST_BODY, TEST_SUBJECT, SetupReport, run
from app.config.settings import AlertConfig, Settings


ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------- fakes

class FakeNotifier(BaseNotifier):
    """A notifier whose delivery outcome is fixed in advance, for send_test()."""

    def __init__(self, name: str, delivered: bool = True, error: str = "") -> None:
        super().__init__()
        self.name = name
        self._delivered = delivered
        self._error = error
        self.sent: list[tuple[str, str]] = []

    def configured(self) -> bool:
        return True

    def send(self, subject: str, body: str) -> DeliveryResult:
        self.sent.append((subject, body))
        return DeliveryResult(self.name, self._delivered, 1, self._error)


class FakeEnv:
    """Records every write; nothing ever touches a real file."""

    def __init__(self, fail_keys: set[str] = frozenset()) -> None:
        self.values: dict[str, str] = {}
        self.fail_keys = fail_keys
        self.write_order: list[str] = []

    def write(self, key: str, value: str) -> None:
        if key in self.fail_keys:
            raise OSError(f"simulated failure writing {key}")
        self.values[key] = value
        self.write_order.append(key)


def loader_for(base: Settings, env: FakeEnv):
    """A settings loader that overlays the fake env's writes onto `base`."""

    def load() -> Settings:
        alerts = base.alerts
        overlaid_keys = {"TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_PASSWORD"}
        if overlaid_keys & set(env.values):
            alerts = AlertConfig(
                channels=tuple(env.values.get("ALERT_CHANNEL", ",".join(base.alerts.channels)).split(",")),
                telegram_bot_token=env.values.get("TELEGRAM_BOT_TOKEN", base.alerts.telegram_bot_token),
                telegram_chat_id=env.values.get("TELEGRAM_CHAT_ID", base.alerts.telegram_chat_id),
                smtp_host=base.alerts.smtp_host, smtp_port=base.alerts.smtp_port,
                smtp_username=base.alerts.smtp_username,
                smtp_password=env.values.get("SMTP_PASSWORD", base.alerts.smtp_password),
                smtp_use_tls=base.alerts.smtp_use_tls, email_from=base.alerts.email_from,
                email_to=base.alerts.email_to,
            )
        return base.with_overrides(alerts=alerts)
    return load


def mock_get_session(status=200, payload=None):
    response = Mock(status_code=status)
    response.json.return_value = {"ok": True, "result": []} if payload is None else payload
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    session = Mock()
    session.get.return_value = response
    return session


def chat_payload(chat_id: int, kind: str = "private", **extra) -> dict:
    chat = {"id": chat_id, "type": kind, **extra}
    return {"ok": True, "result": [{"update_id": 1, "message": {"chat": chat}}]}


# --------------------------------------------------------------- SetupReport

def test_setup_report_ok_reflects_problems():
    report = SetupReport()
    assert report.ok is True
    report.fail("something")
    assert report.ok is False


def test_setup_report_renders_lines_joined_by_newline():
    report = SetupReport()
    report.say("first")
    report.say("second")
    assert report.render() == "first\nsecond"


def test_setup_report_never_receives_a_raw_secret():
    """The report is what gets printed; a token must never land in it verbatim."""
    env = FakeEnv()
    settings = Settings()
    report = run(settings, token_prompt=lambda prompt: "999999:AAApretendtoken",
                env_writer=env.write, loader=loader_for(settings, env),
                session=mock_get_session(payload=chat_payload(42)),
                notifiers=[FakeNotifier("console")])
    assert "AAApretendtoken" not in report.render()
    assert "999999:AAApretendtoken" not in report.render()


# ----------------------------------------------------------- configure_telegram

def test_configure_telegram_without_a_prompt_reports_how_to_get_one():
    settings = Settings()
    report = SetupReport()
    result = alert_setup.configure_telegram(settings, report, token_prompt=None)
    assert result is settings
    assert report.ok is False
    assert "telegram bot token missing" in report.problems
    assert "--token" in report.render()


def test_configure_telegram_rejects_an_obviously_wrong_token():
    settings = Settings()
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_telegram(settings, report, token_prompt=lambda p: "not-a-token",
                                    env_writer=env.write, loader=loader_for(settings, env))
    assert "telegram bot token invalid" in report.problems
    assert env.values == {}     # nothing was written for a rejected token


def test_configure_telegram_rejects_an_empty_token():
    settings = Settings()
    report = SetupReport()
    alert_setup.configure_telegram(settings, report, token_prompt=lambda p: "   ")
    assert "telegram bot token invalid" in report.problems


def test_configure_telegram_saves_a_valid_token_and_enables_the_channel():
    settings = Settings()   # channels = ("console",)
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_telegram(
        settings, report, token_prompt=lambda p: "12345:validlookingtoken",
        env_writer=env.write, loader=loader_for(settings, env),
        session=mock_get_session(payload=chat_payload(555)))
    assert env.values["TELEGRAM_BOT_TOKEN"] == "12345:validlookingtoken"
    assert "telegram" in env.values["ALERT_CHANNEL"].split(",")
    assert "Token saved to .env (not displayed)" in report.render()


def test_configure_telegram_does_not_rewrite_alert_channel_if_already_present():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram")))
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_telegram(
        settings, report, token_prompt=lambda p: "12345:validlookingtoken",
        env_writer=env.write, loader=loader_for(settings, env),
        session=mock_get_session(payload=chat_payload(555)))
    assert "ALERT_CHANNEL" not in env.values


def test_configure_telegram_survives_a_failed_env_write_for_the_token():
    settings = Settings()
    report = SetupReport()
    env = FakeEnv(fail_keys={"TELEGRAM_BOT_TOKEN"})
    alert_setup.configure_telegram(settings, report, token_prompt=lambda p: "12345:token",
                                    env_writer=env.write, loader=loader_for(settings, env))
    assert "could not save telegram bot token" in report.problems
    assert "Could not write .env" in report.render()


def test_configure_telegram_continues_past_a_failed_channel_write():
    """The token is already saved; discovery should still be attempted."""
    settings = Settings()
    report = SetupReport()
    env = FakeEnv(fail_keys={"ALERT_CHANNEL"})
    alert_setup.configure_telegram(
        settings, report, token_prompt=lambda p: "12345:validlookingtoken",
        env_writer=env.write, loader=loader_for(settings, env),
        session=mock_get_session(payload=chat_payload(555)))
    assert "could not update ALERT_CHANNEL" in report.problems
    assert env.values["TELEGRAM_BOT_TOKEN"] == "12345:validlookingtoken"
    assert env.values.get("TELEGRAM_CHAT_ID") == "555"   # discovery still ran


def test_configure_telegram_skips_the_prompt_when_a_token_already_exists():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="existing-token"))
    report = SetupReport()
    env = FakeEnv()
    called = []
    alert_setup.configure_telegram(
        settings, report, token_prompt=lambda p: called.append(1) or "ignored",
        env_writer=env.write, loader=loader_for(settings, env),
        session=mock_get_session(payload=chat_payload(1)))
    assert called == []
    assert "Token: SET" in report.render()
    assert env.values["TELEGRAM_CHAT_ID"] == "1"   # discovery still writes, but to the fake


def test_configure_telegram_skips_discovery_when_chat_id_already_set():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "telegram"), telegram_bot_token="tok",
        telegram_chat_id="777"))
    report = SetupReport()
    session = mock_get_session()
    alert_setup.configure_telegram(settings, report, session=session)
    session.get.assert_not_called()
    assert "SET (777)" in report.render()


def test_configure_telegram_discovers_and_saves_the_first_chat():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="tok"))
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_telegram(
        settings, report, env_writer=env.write, loader=loader_for(settings, env),
        session=mock_get_session(payload=chat_payload(4242, first_name="Alex")))
    assert env.values["TELEGRAM_CHAT_ID"] == "4242"
    assert "Saved TELEGRAM_CHAT_ID=4242" in report.render()
    assert report.ok is True


def test_configure_telegram_notes_ambiguity_with_several_chats():
    payload = {"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 1, "type": "private"}}},
        {"update_id": 2, "message": {"chat": {"id": 2, "type": "private"}}},
    ]}
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="tok"))
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_telegram(settings, report, env_writer=env.write,
                                    loader=loader_for(settings, env),
                                    session=mock_get_session(payload=payload))
    assert "More than one chat was seen" in report.render()


def test_configure_telegram_reports_no_chats_found():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="tok"))
    report = SetupReport()
    alert_setup.configure_telegram(settings, report,
                                    session=mock_get_session(payload={"ok": True, "result": []}))
    assert "telegram chat id unknown" in report.problems
    assert "send it any message" in report.render()


def test_configure_telegram_reports_discovery_failure():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="tok"))
    report = SetupReport()
    alert_setup.configure_telegram(settings, report,
                                    session=mock_get_session(status=401))
    assert "telegram chat discovery failed" in report.problems
    assert "FAILED" in report.render()


def test_configure_telegram_reports_a_failed_chat_id_write():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="tok"))
    report = SetupReport()
    env = FakeEnv(fail_keys={"TELEGRAM_CHAT_ID"})
    alert_setup.configure_telegram(
        settings, report, env_writer=env.write, loader=loader_for(settings, env),
        session=mock_get_session(payload=chat_payload(1)))
    assert "could not save telegram chat id" in report.problems


# --------------------------------------------------------------------- email

def test_check_email_passes_with_everything_set():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "email"), smtp_host="smtp.gmail.com",
        smtp_password="app-password", email_from="me@example.com",
        email_to=("me@example.com",)))
    report = SetupReport()
    alert_setup.check_email(settings, report)
    assert report.ok is True
    assert "app-password" not in report.render()


@pytest.mark.parametrize("field", ["smtp_host", "email_from"])
def test_check_email_flags_each_missing_required_field(field):
    kwargs = dict(channels=("console", "email"), smtp_host="smtp.gmail.com",
                  smtp_password="pw", email_from="a@b.com", email_to=("a@b.com",))
    kwargs[field] = ""
    settings = Settings(alerts=AlertConfig(**kwargs))
    report = SetupReport()
    alert_setup.check_email(settings, report)
    assert report.ok is False


def test_check_email_flags_a_missing_password_with_app_password_hint():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "email"), smtp_host="smtp.gmail.com",
        email_from="a@b.com", email_to=("a@b.com",)))
    report = SetupReport()
    alert_setup.check_email(settings, report)
    assert "SMTP_PASSWORD missing" in report.problems
    assert "App Password" in report.render()


# ------------------------------------------------------------ configure_email

def email_settings(**overrides) -> Settings:
    base = dict(channels=("console", "email"), smtp_host="smtp.gmail.com",
                email_from="a@b.com", email_to=("a@b.com",))
    base.update(overrides)
    return Settings(alerts=AlertConfig(**base))


def test_configure_email_without_a_prompt_reports_how_to_get_an_app_password():
    settings = email_settings()
    report = SetupReport()
    result = alert_setup.configure_email(settings, report, secret_prompt=None)
    assert result is settings
    assert "SMTP_PASSWORD missing" in report.problems
    assert "App passwords" in report.render()
    assert "--token" in report.render()


def test_configure_email_reports_each_missing_field_even_with_a_prompt():
    settings = Settings(alerts=AlertConfig(channels=("console", "email")))
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_email(settings, report, secret_prompt=lambda p: "app-password",
                                env_writer=env.write, loader=loader_for(settings, env))
    assert "SMTP_HOST missing" in report.problems
    assert "EMAIL_FROM missing" in report.problems
    assert "EMAIL_TO missing" in report.problems


def test_configure_email_skips_the_prompt_when_a_password_already_exists():
    settings = email_settings(smtp_password="existing-app-password")
    report = SetupReport()
    called = []
    result = alert_setup.configure_email(
        settings, report, secret_prompt=lambda p: called.append(1) or "ignored")
    assert called == []
    assert result is settings
    assert "SMTP_PASSWORD: SET" in report.render()
    assert "existing-app-password" not in report.render()


def test_configure_email_saves_a_password_from_the_prompt():
    settings = email_settings()
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_email(
        settings, report, secret_prompt=lambda p: "  a-real-app-password  ",
        env_writer=env.write, loader=loader_for(settings, env))
    assert env.values["SMTP_PASSWORD"] == "a-real-app-password"   # trimmed
    assert "Password saved to .env (not displayed)" in report.render()
    assert "a-real-app-password" not in report.render()


def test_configure_email_rejects_an_empty_password():
    settings = email_settings()
    report = SetupReport()
    env = FakeEnv()
    alert_setup.configure_email(settings, report, secret_prompt=lambda p: "   ",
                                env_writer=env.write, loader=loader_for(settings, env))
    assert "SMTP_PASSWORD missing" in report.problems
    assert env.values == {}


def test_configure_email_survives_a_failed_env_write():
    settings = email_settings()
    report = SetupReport()
    env = FakeEnv(fail_keys={"SMTP_PASSWORD"})
    alert_setup.configure_email(settings, report, secret_prompt=lambda p: "app-password",
                                env_writer=env.write, loader=loader_for(settings, env))
    assert "could not save SMTP password" in report.problems
    assert "Could not write .env" in report.render()


def test_configure_email_prompt_message_asks_for_the_password():
    settings = email_settings()
    seen = []
    alert_setup.configure_email(settings, SetupReport(),
                                secret_prompt=lambda p: seen.append(p) or "app-password",
                                env_writer=lambda k, v: None, loader=lambda: settings)
    assert seen and "SMTP" in seen[0]


# ------------------------------------------------------------------ send_test

def test_send_test_sends_the_fixed_subject_and_body():
    notifier = FakeNotifier("console")
    report = SetupReport()
    alert_setup.send_test(Settings(), report, notifiers=[notifier])
    assert notifier.sent == [(TEST_SUBJECT, TEST_BODY)]
    assert "PAPER TRADING ONLY" in TEST_BODY


def test_send_test_reports_every_channels_delivery_status():
    good = FakeNotifier("console", delivered=True)
    bad = FakeNotifier("telegram", delivered=False, error="RuntimeError")
    report = SetupReport()
    alert_setup.send_test(Settings(), report, notifiers=[good, bad])
    assert "console    OK" in report.render()
    assert "telegram   FAILED (RuntimeError)" in report.render()
    assert "telegram delivery failed" in report.problems
    assert len(report.deliveries) == 2


def test_send_test_with_all_channels_healthy_has_no_problems():
    report = SetupReport()
    alert_setup.send_test(Settings(), report, notifiers=[FakeNotifier("console")])
    assert report.ok is True


# ----------------------------------------------------------------------- run

def test_run_with_console_only_and_no_prompt_gives_instructions_and_sends_nothing():
    """Console-only is a working, valid state — not a failure — so `ok` stays
    True; the CLI exits 0 and simply tells the operator how to add a channel."""
    report = run(Settings(), token_prompt=None, notifiers=[FakeNotifier("console")])
    assert report.ok is True
    assert "setup-alerts --token" in report.render()
    assert report.deliveries == []       # send_test was never reached


def test_run_with_console_only_and_a_prompt_offers_telegram_setup():
    settings = Settings()
    env = FakeEnv()
    report = run(settings, token_prompt=lambda p: "1:tok",
                env_writer=env.write, loader=loader_for(settings, env),
                session=mock_get_session(payload=chat_payload(1)),
                notifiers=[FakeNotifier("console")])
    assert "Telegram" in report.render()
    assert env.values["TELEGRAM_BOT_TOKEN"] == "1:tok"
    assert report.deliveries       # falls through to send_test afterwards


def test_run_with_telegram_already_configured_skips_straight_to_the_test_send():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "telegram"), telegram_bot_token="tok",
        telegram_chat_id="1"))
    report = run(settings, notifiers=[FakeNotifier("console"), FakeNotifier("telegram")])
    assert report.ok is True
    assert len(report.deliveries) == 2


def test_run_with_email_configured_checks_it_and_still_sends():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "email"), smtp_host="smtp.gmail.com",
        smtp_password="pw", email_from="a@b.com", email_to=("a@b.com",)))
    report = run(settings, notifiers=[FakeNotifier("console"), FakeNotifier("email")])
    assert "Email" in report.render()
    assert report.ok is True


def test_run_with_email_enabled_and_a_prompt_collects_the_password():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "email"), smtp_host="smtp.gmail.com",
        email_from="a@b.com", email_to=("a@b.com",)))
    env = FakeEnv()
    report = run(settings, token_prompt=lambda p: "app-password",
                env_writer=env.write, loader=loader_for(settings, env),
                notifiers=[FakeNotifier("console"), FakeNotifier("email")])
    assert env.values["SMTP_PASSWORD"] == "app-password"
    assert "app-password" not in report.render()
    assert report.ok is True
    assert len(report.deliveries) == 2


def test_run_with_both_telegram_and_email_configures_both():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "telegram", "email"),
        telegram_bot_token="tok", telegram_chat_id="1",
        smtp_host="smtp.gmail.com", smtp_password="pw",
        email_from="a@b.com", email_to=("a@b.com",)))
    report = run(settings, notifiers=[FakeNotifier("console"), FakeNotifier("telegram"),
                                      FakeNotifier("email")])
    assert "Telegram" in report.render() and "Email" in report.render()
    assert report.ok is True
    assert len(report.deliveries) == 3


def test_run_success_message_gives_the_restart_instructions():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "telegram"), telegram_bot_token="tok",
        telegram_chat_id="1"))
    report = run(settings, notifiers=[FakeNotifier("console"), FakeNotifier("telegram")])
    assert "All configured alert channels are working" in report.render()
    assert "data\\STOP" in report.render()


def test_run_failure_message_asks_to_fix_and_retry():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram"),
                                           telegram_bot_token="tok"))
    report = run(settings, token_prompt=None,
                session=mock_get_session(payload={"ok": True, "result": []}),
                notifiers=[FakeNotifier("console")])
    assert report.ok is False
    assert "Fix the items above and run this command again" in report.render()


def test_run_never_calls_the_network_when_only_console_is_wanted_and_no_prompt():
    session = mock_get_session()
    run(Settings(), token_prompt=None, session=session, notifiers=[FakeNotifier("console")])
    session.get.assert_not_called()


def test_run_default_settings_argument_is_carried_through_to_the_report():
    settings = Settings(alerts=AlertConfig(
        channels=("console", "telegram"), telegram_bot_token="tok", telegram_chat_id="1"))
    report = run(settings, notifiers=[FakeNotifier("console")])
    assert report.settings is not None
    assert report.settings.alerts.telegram_chat_id == "1"


# ----------------------------------------------------------------- CLI wiring

def run_cli(args: list[str], timeout: float = 20.0,
           extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run the real CLI as a subprocess.

    `extra_env` is layered over the current process environment, which
    `load_settings()` prefers over whatever is in the real `.env` file (see
    `app/config/settings.py`). Tests use this to force a specific, safe
    configuration for the subprocess without ever reading or depending on the
    repository's actual `.env` — so a regression test stays valid, and stays
    network-free, no matter what channels the operator has since configured.
    """
    import os

    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return subprocess.run([sys.executable, "main.py", *args],
                          cwd=ROOT, capture_output=True, text=True,
                          timeout=timeout, env=env)


def test_setup_alerts_cli_returns_without_a_token_flag_and_does_not_hang():
    """Regression test for the isatty() hang: this must return well within the
    short timeout, not merely within pytest's default.

    ALERT_CHANNEL is forced to console-only via the subprocess environment, so
    this test can never make a real network call regardless of what is
    actually configured in the repository's .env.
    """
    result = run_cli(["setup-alerts"], timeout=15.0, extra_env={"ALERT_CHANNEL": "console"})
    assert result.returncode == 0
    assert "Alert channel setup" in result.stdout
    assert "Only the console channel is configured" in result.stdout


def test_setup_alerts_cli_help_documents_the_token_flag():
    result = run_cli(["--help"])
    assert result.returncode == 0
    assert "--token" in result.stdout
    assert "setup-alerts" in result.stdout
