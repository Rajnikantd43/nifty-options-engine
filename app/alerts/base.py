"""Notifier interface and shared delivery semantics.

A notification failure must never stop market analysis. Every notifier returns a
`DeliveryResult` instead of raising, retries a bounded number of times with
backoff, and records its own health so the startup banner and health monitor can
report a degraded channel honestly.
"""

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.utils.logging import get_logger
from app.utils.time_utils import now_ist

LOGGER = get_logger("alerts")

_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (0.0, 1.0, 3.0)


@dataclass(frozen=True)
class DeliveryResult:
    channel: str
    delivered: bool
    attempts: int
    error: str = ""
    sent_at: datetime | None = None

    @property
    def status(self) -> str:
        return "OK" if self.delivered else "FAILED"


class Notifier(Protocol):
    """Every channel implements this and nothing more."""

    name: str

    def configured(self) -> bool: ...

    def send(self, subject: str, body: str, attachments=()) -> DeliveryResult: ...


class BaseNotifier:
    """Retry, backoff, health tracking and exception containment."""

    name = "base"

    def __init__(self) -> None:
        self.last_error = ""
        self.last_success_at: datetime | None = None
        self.consecutive_failures = 0
        self.sent_count = 0

    def configured(self) -> bool:  # pragma: no cover - overridden
        return False

    def healthy(self) -> bool:
        """A channel is unhealthy after repeated failures, not after one."""
        return self.configured() and self.consecutive_failures < _MAX_ATTEMPTS

    def _deliver(self, subject: str, body: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def send(self, subject: str, body: str, attachments=()) -> DeliveryResult:
        """`attachments` is passed only when given, so channels without attachment support are unchanged."""
        if not self.configured():
            return DeliveryResult(self.name, False, 0, "channel is not configured")

        last_error = ""
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if attempt > 1:
                time.sleep(_BACKOFF_SECONDS[min(attempt - 1, len(_BACKOFF_SECONDS) - 1)])
            try:
                if attachments:
                    self._deliver(subject, body, attachments)
                else:
                    self._deliver(subject, body)
            except Exception as error:
                # Only the exception type is recorded: a provider error string
                # can contain a bot token or an SMTP credential.
                last_error = type(error).__name__
                LOGGER.warning("%s delivery attempt %d failed (%s)",
                               self.name, attempt, last_error)
                continue
            self.sent_count += 1
            self.consecutive_failures = 0
            self.last_success_at = now_ist()
            self.last_error = ""
            LOGGER.info("Alert delivered via %s", self.name)
            return DeliveryResult(self.name, True, attempt, sent_at=self.last_success_at)

        self.consecutive_failures += 1
        self.last_error = last_error
        LOGGER.error("%s delivery failed after %d attempts (%s)",
                     self.name, _MAX_ATTEMPTS, last_error)
        return DeliveryResult(self.name, False, _MAX_ATTEMPTS, last_error)
