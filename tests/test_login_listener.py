"""Browser callback login tests; no real browser, network, or .env writes."""

from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.broker import auth
from app.broker.upstox import BrokerError
from app.config.settings import Settings


def settings():
    return Settings(upstox_api_key="test-client-identifier", upstox_api_secret="test-secret",
                    upstox_redirect_uri="http://127.0.0.1:5000/callback")


def test_browser_listener_saves_token_without_displaying_url(monkeypatch, capsys):
    state = {}
    server = Mock()

    def create_server(address, handler):
        state["handler"] = handler
        return server

    def open_browser(url):
        state["oauth_state"] = parse_qs(urlsplit(url).query)["state"][0]
        return True

    def callback():
        state["handler"].captured = "/callback?code=test-code&state=" + state["oauth_state"]

    server.handle_request.side_effect = callback
    monkeypatch.setattr(auth, "HTTPServer", create_server)
    monkeypatch.setattr("webbrowser.open", open_browser)
    exchange = Mock(return_value="test-private-token")
    save = Mock()
    monkeypatch.setattr(auth.UpstoxClient, "exchange_code", exchange)
    monkeypatch.setattr(auth, "_save_token", save)
    auth.login_with_listener(settings(), open_browser=True)
    exchange.assert_called_once_with("test-code")
    save.assert_called_once_with("test-private-token")
    server.server_close.assert_called_once()
    output = capsys.readouterr().out
    assert "test-client-identifier" not in output
    assert "test-private-token" not in output
    assert "test-secret" not in output


def test_failed_browser_launch_closes_listener(monkeypatch):
    server = Mock()
    monkeypatch.setattr(auth, "HTTPServer", lambda *args: server)
    monkeypatch.setattr("webbrowser.open", lambda url: False)
    with pytest.raises(BrokerError, match="Could not open"):
        auth.login_with_listener(settings(), open_browser=True)
    server.server_close.assert_called_once()
