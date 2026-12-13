"""Console notifier. Always available, so there is always one working channel."""

import sys

from app.alerts.base import BaseNotifier


class ConsoleNotifier(BaseNotifier):
    """Writes the alert to stdout. Required channel; cannot be unconfigured."""

    name = "console"

    def __init__(self, stream=None) -> None:
        super().__init__()
        self._stream = stream

    def configured(self) -> bool:
        return True

    def _deliver(self, subject: str, body: str) -> None:
        stream = self._stream if self._stream is not None else sys.stdout
        stream.write("\n" + body.rstrip() + "\n")
        stream.flush()
