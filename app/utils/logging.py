"""Rotating logs with a mandatory secret-redaction filter.

The filter is defence in depth. Call sites are still expected not to log
secrets, but one careless `%s` of a WebSocket URL would otherwise persist a
single-use authorisation code to disk. The V3 feed URL carries `?code=...`,
so this is a concrete risk, not a theoretical one.
"""

import logging
import logging.handlers
import re
import sys
from pathlib import Path

from app.config.settings import Settings


# Patterns are ordered from most specific to least. Each keeps enough context
# for the line to remain diagnosable while removing the secret itself.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-~+/=]{8,}"), r"\1 <redacted>"),
    (re.compile(r"(?i)\b(code|access_token|client_secret|api_secret|api_key|token|"
                r"requestId|bot_token|password|authorization)\b(\s*[:=]\s*)"
                r"[\"']?[A-Za-z0-9._\-~+/=]{4,}[\"']?"), r"\1\2<redacted>"),
    (re.compile(r"(?i)(https?|wss?)://[^\s]*[?&](code|token|requestId)=[^\s&]+"),
     r"\1://<redacted-url>"),
    (re.compile(r"(?i)/bot\d+:[A-Za-z0-9_\-]+"), "/bot<redacted>"),
)


class RedactingFilter(logging.Filter):
    """Rewrite formatted messages and args so secrets never reach a handler."""

    def __init__(self, extra_literals: tuple[str, ...] = ()) -> None:
        super().__init__()
        # Exact known secret values, longest first so substrings do not shadow.
        self._literals = tuple(sorted(
            (value for value in extra_literals if value and len(value) >= 4),
            key=len, reverse=True,
        ))

    def _scrub(self, text: str) -> str:
        for literal in self._literals:
            text = text.replace(literal, "<redacted>")
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - a broken record must still log
            record.args = ()
            return True
        scrubbed = self._scrub(message)
        if scrubbed != message:
            record.msg = scrubbed
            record.args = ()
        if record.exc_text:
            record.exc_text = self._scrub(record.exc_text)
        return True


class _ConsoleFormatter(logging.Formatter):
    """Operator-facing single line: `09:20 | message`."""

    def format(self, record: logging.LogRecord) -> str:
        record.message = record.getMessage()
        stamp = self.formatTime(record, "%H:%M:%S")
        if record.levelno >= logging.WARNING:
            return f"{stamp} | {record.levelname} | {record.message}"
        return f"{stamp} | {record.message}"


def secret_literals(settings: Settings) -> tuple[str, ...]:
    """Every configured secret value, for exact-match redaction."""
    alerts, ai = settings.alerts, settings.ai
    return (
        settings.upstox_api_secret,
        settings.upstox_access_token,
        alerts.telegram_bot_token,
        alerts.smtp_password,
        ai.anthropic_api_key,
        ai.openai_api_key,
        settings.live.order_proxy_url,
    )


def configure_logging(settings: Settings, console: bool = True) -> logging.Logger:
    """Install rotating file logs plus a concise console stream. Idempotent."""
    log_dir = settings.storage.log_path()
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    redaction = RedactingFilter(secret_literals(settings))
    file_format = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    )

    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        for filename, level in (("app.log", logging.DEBUG), ("error.log", logging.WARNING)):
            handler = logging.handlers.RotatingFileHandler(
                log_dir / filename,
                maxBytes=settings.storage.log_max_bytes,
                backupCount=settings.storage.log_backup_count,
                encoding="utf-8",
                delay=True,
            )
            handler.setLevel(level)
            handler.setFormatter(file_format)
            handler.addFilter(redaction)
            root.addHandler(handler)
    except OSError:
        # A read-only or locked log directory must not stop market analysis.
        print("Warning: log directory is not writable; continuing with console only.",
              file=sys.stderr)

    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setLevel(getattr(logging, settings.log_level, logging.INFO))
        stream.setFormatter(_ConsoleFormatter())
        stream.addFilter(redaction)
        root.addHandler(stream)

    # Third-party chatter would otherwise bury the operational lines, and
    # urllib3 debug logging can echo full request URLs.
    # The OpenAI and Anthropic SDKs log full request/response headers and
    # cookies at DEBUG, which bloated app.log by hundreds of KB a day.
    for noisy in ("urllib3", "websocket", "requests", "anthropic", "openai",
                  "httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return logging.getLogger("nifty")


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"nifty.{name}")


def log_path_for(settings: Settings, filename: str) -> Path:
    return settings.storage.log_path() / filename
