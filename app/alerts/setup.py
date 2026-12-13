"""Interactive alert-channel setup.

Kept out of `main.py` so it can be tested without a terminal or a network. Every
external dependency is injectable: the token prompt, the `.env` writer, the HTTP
session used for chat discovery, and the notifier list.

The bot token and SMTP password are read through a hidden prompt and written
straight to `.env`. Neither is ever echoed, logged, or printed back — the
report only ever says SET or NOT SET.

`SetupReport` and the injectable defaults are shared with `app/analysis/ai_setup.py`
via `app/utils/env_setup.py`, so both setup flows behave identically and are
guarded by the same test-suite safety net.
"""

from typing import Sequence

from app.alerts.base import Notifier
from app.config.settings import Settings
from app.utils.env_setup import (
    EnvWriter, SettingsLoader, SetupReport, TokenPrompt, default_loader, write_env,
)

TEST_SUBJECT = "[PAPER] NIFTY analyzer - test alert"
TEST_BODY = ("This is a test alert from the NIFTY 50 options analyzer.\n\n"
             "If you can read this, remote alerts are working.\n\n"
             "PAPER TRADING ONLY - this system never places an order.")

# Kept as module-level aliases: existing call sites in this file default their
# `env_writer`/`loader` parameters to these names.
_write_env = write_env
_default_loader = default_loader


def configure_telegram(
    settings: Settings,
    report: SetupReport,
    token_prompt: TokenPrompt | None = None,
    env_writer: EnvWriter = _write_env,
    loader: SettingsLoader = _default_loader,
    session=None,
) -> Settings:
    """Ensure a bot token and chat id are configured, discovering the chat id."""
    report.say()
    report.say("Telegram")
    report.say("-" * 40)

    if not settings.alerts.telegram_bot_token:
        if token_prompt is None:
            report.say("  TELEGRAM_BOT_TOKEN is not set in .env.")
            report.say("  Message @BotFather on Telegram, send /newbot, follow the")
            report.say("  prompts, then in your own terminal run:")
            report.say("    python main.py setup-alerts --token")
            report.say("  which asks for the token with a hidden prompt and never")
            report.say("  displays, logs, or echoes it.")
            report.fail("telegram bot token missing")
            return settings

        token = (token_prompt("Paste the BotFather token (hidden): ") or "").strip()
        if not token or ":" not in token:
            report.say("  That does not look like a BotFather token "
                       "(expected digits, a colon, then letters).")
            report.fail("telegram bot token invalid")
            return settings
        try:
            env_writer("TELEGRAM_BOT_TOKEN", token)
        except OSError:
            report.say("  Could not write .env. Check file permissions.")
            report.fail("could not save telegram bot token")
            return settings
        report.say("  Token saved to .env (not displayed).")

        channels = list(settings.alerts.channels)
        if "telegram" not in channels:
            channels.append("telegram")
            try:
                env_writer("ALERT_CHANNEL", ",".join(channels))
                report.say(f"  ALERT_CHANNEL set to {','.join(channels)}")
            except OSError:
                report.fail("could not update ALERT_CHANNEL")
        settings = loader()
    else:
        report.say("  Token: SET")

    if settings.alerts.telegram_chat_id:
        report.say(f"  Chat id: SET ({settings.alerts.telegram_chat_id})")
        return settings

    from app.alerts.telegram import discover_chats

    report.say("  Chat id: not set, discovering it from Telegram...")
    try:
        chats = discover_chats(settings.alerts, session)
    except RuntimeError as error:
        report.say(f"  FAILED: {error}")
        report.fail("telegram chat discovery failed")
        return settings

    if not chats:
        report.say("  No chats found yet. Open Telegram, find your new bot, and")
        report.say("  send it any message (for example /start), then run this again.")
        report.fail("telegram chat id unknown")
        return settings

    for chat_id, label in chats:
        report.say(f"    {chat_id}  {label}")
    chosen = chats[0][0]
    try:
        env_writer("TELEGRAM_CHAT_ID", chosen)
    except OSError:
        report.say("  Could not write .env; set TELEGRAM_CHAT_ID manually.")
        report.fail("could not save telegram chat id")
        return settings
    report.say(f"  Saved TELEGRAM_CHAT_ID={chosen} to .env")
    if len(chats) > 1:
        report.say("  More than one chat was seen; the most recent was chosen.")
        report.say("  Edit TELEGRAM_CHAT_ID in .env if that is the wrong one.")
    return loader()


def check_email(settings: Settings, report: SetupReport) -> None:
    """Report on the SMTP configuration without sending anything yet."""
    report.say()
    report.say("Email")
    report.say("-" * 40)
    config = settings.alerts
    for label, value in (("SMTP_HOST", config.smtp_host),
                         ("EMAIL_FROM", config.email_from),
                         ("EMAIL_TO", ", ".join(config.email_to))):
        report.say(f"  {label}: {value or 'NOT SET'}")
        if not value:
            report.fail(f"{label} missing")
    report.say(f"  SMTP_PASSWORD: {'SET' if config.smtp_password else 'NOT SET'}")
    if not config.smtp_password:
        report.say("  Gmail needs an App Password, not your account password.")
        report.fail("SMTP_PASSWORD missing")


def configure_email(
    settings: Settings,
    report: SetupReport,
    secret_prompt: TokenPrompt | None = None,
    env_writer: EnvWriter = _write_env,
    loader: SettingsLoader = _default_loader,
) -> Settings:
    """Report the SMTP configuration and, given a prompt, collect the password.

    Host, from-address and recipients are ordinary configuration — they may be
    set directly in `.env` or by the caller ahead of time. The SMTP password is
    the one field this function will prompt for, because it is a credential and
    must never travel through anything other than a hidden terminal prompt.
    """
    report.say()
    report.say("Email")
    report.say("-" * 40)
    config = settings.alerts

    for label, value in (("SMTP_HOST", config.smtp_host),
                         ("EMAIL_FROM", config.email_from),
                         ("EMAIL_TO", ", ".join(config.email_to))):
        report.say(f"  {label}: {value or 'NOT SET'}")
        if not value:
            report.fail(f"{label} missing")

    if config.smtp_password:
        report.say("  SMTP_PASSWORD: SET")
        return settings

    if secret_prompt is None:
        report.say("  SMTP_PASSWORD is not set in .env.")
        report.say("  For Gmail: Google Account -> Security -> 2-Step Verification")
        report.say("  -> App passwords -> create one for \"Mail\". Then in your own")
        report.say("  terminal run:")
        report.say("    python main.py setup-alerts --token")
        report.say("  which asks for it with a hidden prompt and never displays,")
        report.say("  logs, or echoes it.")
        report.fail("SMTP_PASSWORD missing")
        return settings

    password = (secret_prompt("Paste the SMTP / App Password (hidden): ") or "").strip()
    if not password:
        report.say("  No password entered.")
        report.fail("SMTP_PASSWORD missing")
        return settings
    try:
        env_writer("SMTP_PASSWORD", password)
    except OSError:
        report.say("  Could not write .env. Check file permissions.")
        report.fail("could not save SMTP password")
        return settings
    report.say("  Password saved to .env (not displayed).")
    return loader()


def send_test(settings: Settings, report: SetupReport,
              notifiers: Sequence[Notifier] | None = None) -> None:
    """Send one real test alert through every configured channel."""
    from app.alerts.manager import AlertManager, build_notifiers

    manager = AlertManager(settings,
                           list(notifiers) if notifiers is not None
                           else build_notifiers(settings))
    report.say()
    report.say("Sending a test alert to every configured channel...")
    manager.notify(TEST_SUBJECT, TEST_BODY)

    report.say()
    report.say("Delivery results")
    report.say("-" * 40)
    for result in manager.deliveries:
        detail = f" ({result.error})" if result.error else ""
        report.say(f"  {result.channel:<10} {result.status}{detail}")
        if not result.delivered:
            report.fail(f"{result.channel} delivery failed")
    report.deliveries = list(manager.deliveries)
    manager.close()


def run(
    settings: Settings,
    token_prompt: TokenPrompt | None = None,
    env_writer: EnvWriter = _write_env,
    loader: SettingsLoader = _default_loader,
    session=None,
    notifiers: Sequence[Notifier] | None = None,
) -> SetupReport:
    """Full setup: configure, verify, and send a test alert."""
    report = SetupReport()
    report.say("Alert channel setup")
    report.say("=" * 40)
    report.say(f"Configured channels: {', '.join(settings.alerts.channels)}")

    wants_telegram = "telegram" in settings.alerts.channels
    wants_email = "email" in settings.alerts.channels

    if not wants_telegram and not wants_email:
        if token_prompt is not None:
            # Offer to set Telegram up even though it is not yet enabled, so the
            # operator does not have to hand-edit .env before running this.
            report.say()
            report.say("Only the console channel is configured.")
            settings = configure_telegram(settings, report, token_prompt,
                                          env_writer, loader, session)
        else:
            report.say()
            report.say("Only the console channel is configured, so alerts stay in")
            report.say("this terminal and in the log file. To reach your phone, run")
            report.say("this in your own terminal (not redirected, not scripted) and")
            report.say("it will walk you through Telegram setup, asking for the bot")
            report.say("token with a hidden prompt:")
            report.say("  python main.py setup-alerts --token")
            report.settings = settings
            return report
    else:
        if wants_telegram:
            settings = configure_telegram(settings, report, token_prompt,
                                          env_writer, loader, session)
        if wants_email:
            settings = configure_email(settings, report, token_prompt,
                                       env_writer, loader)

    send_test(settings, report, notifiers)
    report.settings = settings

    report.say()
    if report.problems:
        report.say("Unresolved: " + "; ".join(dict.fromkeys(report.problems)))
        report.say("Fix the items above and run this command again.")
    else:
        report.say("All configured alert channels are working.")
        report.say("Restart the live session so it picks up the new configuration:")
        report.say("  New-Item -ItemType File -Force data\\STOP    # then relaunch")
    return report
