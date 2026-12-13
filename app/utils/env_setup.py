"""Shared building blocks for interactive `.env` configuration commands.

Used by `app/alerts/setup.py` (Telegram, email) and `app/analysis/ai_setup.py`
(Anthropic). Every external effect an interactive setup flow needs — a hidden
secret prompt, an `.env` writer, and a settings reload — is expressed here as
an injectable callable, so every caller is fully testable without a terminal, a
real `.env` file, or a network call.

The production defaults (`write_env`, `default_loader`) touch the real project
`.env`. Tests must always inject a fake in their place; `tests/conftest.py`
blocks `dotenv.set_key` during the test session as a backstop, because this
exact mistake — a test forgetting to inject a fake and silently writing to the
real `.env` — has happened once already.
"""

from dataclasses import dataclass, field
from typing import Callable

from app.alerts.base import DeliveryResult
from app.config.settings import PROJECT_ROOT, Settings

TokenPrompt = Callable[[str], str]
EnvWriter = Callable[[str, str], None]
SettingsLoader = Callable[[], Settings]


@dataclass
class SetupReport:
    """What an interactive setup command did, in printable form.

    No secret may ever enter `lines`: every setup flow prints SET/NOT SET or a
    safe error class, never the value itself.
    """

    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    deliveries: list[DeliveryResult] = field(default_factory=list)
    settings: Settings | None = None

    def say(self, text: str = "") -> None:
        self.lines.append(text)

    def fail(self, problem: str) -> None:
        self.problems.append(problem)

    @property
    def ok(self) -> bool:
        return not self.problems

    def render(self) -> str:
        return "\n".join(self.lines)


def write_env(key: str, value: str) -> None:
    """Write one key to the project's real `.env`. The production default."""
    from dotenv import set_key
    set_key(str(PROJECT_ROOT / ".env"), key, value, quote_mode="always")


def default_loader() -> Settings:
    """Reload settings from the real `.env` and the process environment."""
    from app.config.settings import load_settings
    return load_settings()
