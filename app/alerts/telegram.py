"""Telegram notifier.

The bot token and chat id come from the environment only. The token is never
logged: the request URL contains it, so only the response status is recorded,
and the logging redaction filter rewrites `/bot<token>` patterns as a backstop.
"""

import requests

from app.alerts.base import BaseNotifier
from app.config.settings import AlertConfig

_API = "https://api.telegram.org"
_MAX_MESSAGE_LENGTH = 4096


class TelegramNotifier(BaseNotifier):
    name = "telegram"

    def __init__(self, config: AlertConfig, session: requests.Session | None = None) -> None:
        super().__init__()
        self.config = config
        self.session = session if session is not None else requests.Session()

    def configured(self) -> bool:
        return self.config.telegram_ready()

    def _deliver(self, subject: str, body: str) -> None:
        text = f"{subject}\n{body}" if subject else body
        # Telegram rejects anything longer; a truncated alert beats no alert.
        if len(text) > _MAX_MESSAGE_LENGTH:
            text = text[:_MAX_MESSAGE_LENGTH - 20].rstrip() + "\n... (truncated)"

        response = self.session.post(
            f"{_API}/bot{self.config.telegram_bot_token}/sendMessage",
            json={
                "chat_id": self.config.telegram_chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=(5, 15),
            allow_redirects=False,
        )
        with response:
            if response.status_code != 200:
                raise RuntimeError(f"Telegram returned HTTP {response.status_code}")
            try:
                payload = response.json()
            except ValueError:
                raise RuntimeError("Telegram returned a non-JSON response") from None
            if not payload.get("ok"):
                # Deliberately does not include the response body, which echoes
                # request parameters.
                raise RuntimeError("Telegram reported a failed send")

    def close(self) -> None:
        self.session.close()


def discover_chats(config: AlertConfig,
                   session: requests.Session | None = None) -> list[tuple[str, str]]:
    """Find chat ids that have messaged the bot, via getUpdates.

    Saves the operator from hand-assembling a getUpdates URL that contains the
    bot token. Returns (chat_id, description) pairs, newest first. Raises
    RuntimeError with a safe message; the token is never included.
    """
    if not config.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set in .env")

    owned = session is None
    client = session if session is not None else requests.Session()
    try:
        response = client.get(
            f"{_API}/bot{config.telegram_bot_token}/getUpdates",
            timeout=(5, 15), allow_redirects=False)
        with response:
            if response.status_code == 401:
                raise RuntimeError(
                    "Telegram rejected the bot token. Check TELEGRAM_BOT_TOKEN in .env.")
            if response.status_code != 200:
                raise RuntimeError(f"Telegram returned HTTP {response.status_code}")
            try:
                payload = response.json()
            except ValueError:
                raise RuntimeError("Telegram returned a non-JSON response") from None
    except requests.RequestException as error:
        raise RuntimeError(
            f"Could not reach Telegram ({type(error).__name__})") from None
    finally:
        if owned:
            client.close()

    if not payload.get("ok"):
        raise RuntimeError("Telegram reported a failed getUpdates call")

    found: dict[str, str] = {}
    for update in payload.get("result") or []:
        if not isinstance(update, dict):
            continue
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            body = update.get(key)
            if not isinstance(body, dict):
                continue
            chat = body.get("chat")
            if not isinstance(chat, dict) or chat.get("id") is None:
                continue
            label = " ".join(str(chat.get(field) or "") for field in
                             ("type", "title", "username", "first_name")).strip()
            chat_id = str(chat["id"])
            # Drop and reinsert on every mention, so a chat that has messaged
            # again moves to the end. Without this, a chat's position is fixed
            # by its FIRST message, so a chat that messaged only once early on
            # would outrank one that has been active ever since.
            found.pop(chat_id, None)
            found[chat_id] = label or "chat"
    # Newest first: dict preserves insertion order, and updates arrive oldest first.
    return list(reversed(list(found.items())))
