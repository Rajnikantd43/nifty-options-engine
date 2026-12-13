"""SMTP email notifier.

Credentials come from the environment only. TLS is used by default and the
password is never logged. `smtplib` is used directly so no extra dependency is
required for the one remote channel most people already have.
"""

import smtplib
from email.message import EmailMessage

from app.alerts.base import BaseNotifier
from app.config.settings import AlertConfig


class EmailNotifier(BaseNotifier):
    name = "email"

    def __init__(self, config: AlertConfig, transport=None) -> None:
        super().__init__()
        self.config = config
        # Injectable so tests never open a socket.
        self._transport = transport

    def configured(self) -> bool:
        return self.config.email_ready()

    def _build(self, subject: str, body: str, attachments=()) -> EmailMessage:
        """`attachments` is a sequence of (filename, bytes, maintype, subtype)."""
        message = EmailMessage()
        message["Subject"] = subject or "NIFTY options analyzer"
        message["From"] = self.config.email_from
        message["To"] = ", ".join(self.config.email_to)
        message.set_content(body)
        for filename, data, maintype, subtype in attachments:
            message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
        return message

    def _deliver(self, subject: str, body: str, attachments=()) -> None:
        message = self._build(subject, body, attachments)
        if self._transport is not None:
            self._transport(message, self.config)
            return

        config = self.config
        with smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=20) as server:
            server.ehlo()
            if config.smtp_use_tls:
                server.starttls()
                server.ehlo()
            if config.smtp_username and config.smtp_password:
                server.login(config.smtp_username, config.smtp_password)
            server.send_message(message)
