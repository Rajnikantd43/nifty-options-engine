"""Mocked broker tests: no credentials or live requests needed."""

from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from app.broker.auth import authorization_url, callback_code
from app.broker.upstox import BrokerError, UpstoxClient
from app.config.settings import Settings


def client_for(payload=None, status=200):
    response = Mock(status_code=status)
    response.json.return_value = payload
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    session = Mock()
    session.request.return_value = response
    settings = Settings(upstox_access_token="private-token", upstox_api_key="key",
                        upstox_api_secret="private-secret",
                        upstox_redirect_uri="http://localhost:8080/callback")
    return UpstoxClient(settings, session), session, response


def test_profile_uses_read_only_endpoint_and_bounded_timeout(caplog):
    client, session, _ = client_for({"status": "success", "data": {"is_active": True}})
    client.check_connection()
    args, kwargs = session.request.call_args
    assert args == ("GET", "https://api.upstox.com/v2/user/profile")
    assert kwargs["headers"]["Authorization"] == "Bearer private-token"
    assert kwargs["timeout"] == (5, 20)
    assert kwargs["allow_redirects"] is False
    assert "private-token" not in caplog.text


def test_missing_token_does_not_send_request():
    session = Mock()
    with pytest.raises(BrokerError, match="UPSTOX_ACCESS_TOKEN"):
        UpstoxClient(Settings(), session).check_connection()
    session.request.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 302])
def test_http_errors_are_safe_and_not_retried(status, caplog):
    client, session, _ = client_for({"error": "private-secret"}, status)
    with pytest.raises(BrokerError) as error:
        client.check_connection()
    assert "private-secret" not in str(error.value) + caplog.text
    session.request.assert_called_once()


@pytest.mark.parametrize("exception", [requests.Timeout, requests.ConnectionError])
def test_network_errors_are_sanitized(exception):
    client, session, _ = client_for()
    session.request.side_effect = exception("private-token")
    with pytest.raises(BrokerError) as error:
        client.check_connection()
    assert "private-token" not in str(error.value)


@pytest.mark.parametrize("payload", [[], {}, {"status": "error"},
    {"status": "success", "data": {}},
    {"status": "success", "data": {"is_active": False}},
    {"status": "success", "data": {"is_active": "true"}}])
def test_invalid_profile_fails(payload):
    client, _, _ = client_for(payload)
    with pytest.raises(BrokerError):
        client.check_connection()


def test_malformed_json():
    client, _, response = client_for()
    response.json.side_effect = ValueError("sensitive response")
    with pytest.raises(BrokerError, match="malformed JSON"):
        client.check_connection()


def test_token_exchange_uses_documented_form():
    client, session, _ = client_for({"access_token": "new-token"})
    assert client.exchange_code("single-use") == "new-token"
    args, kwargs = session.request.call_args
    assert args == ("POST", "https://api.upstox.com/v2/login/authorization/token")
    assert kwargs["data"]["grant_type"] == "authorization_code"
    assert kwargs["data"]["code"] == "single-use"
    assert kwargs["data"]["client_secret"] == "private-secret"
    session.request.assert_called_once()


@pytest.mark.parametrize("token", [None, "", 123, "bad\ntoken"])
def test_invalid_token_response(token):
    client, _, _ = client_for({"access_token": token})
    with pytest.raises(BrokerError):
        client.exchange_code("single-use")


def test_authorization_url_and_valid_callback():
    client, _, _ = client_for()
    url = authorization_url(client.settings, "random-state")
    query = parse_qs(urlsplit(url).query)
    assert query["state"] == ["random-state"]
    assert query["redirect_uri"] == [client.settings.upstox_redirect_uri]
    assert "private-secret" not in url
    assert callback_code("http://localhost:8080/callback?code=abc&state=random-state",
                         client.settings.upstox_redirect_uri, "random-state") == "abc"


@pytest.mark.parametrize("suffix", ["?code=abc", "?code=abc&state=wrong",
    "?code=a&code=b&state=expected", "?code=a&state=expected&state=expected",
    "?error=denied&state=expected", "?code=&state=expected"])
def test_callback_rejects_invalid_parameters(suffix):
    with pytest.raises(BrokerError):
        callback_code("http://localhost/callback" + suffix,
                      "http://localhost/callback", "expected")


def test_callback_rejects_wrong_destination():
    with pytest.raises(BrokerError):
        callback_code("https://other.example/callback?code=a&state=s",
                      "http://localhost/callback", "s")


def test_login_saves_token_without_printing_it(monkeypatch, tmp_path, capsys):
    from app.broker import auth
    from dotenv import dotenv_values

    client, _, _ = client_for()
    path = tmp_path / ".env"
    path.write_text("APP_ENV=test\nUPSTOX_ACCESS_TOKEN=old\n", encoding="utf-8")
    monkeypatch.setattr(auth, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(auth.secrets, "token_urlsafe", lambda n: "state")
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt:
                        "http://localhost:8080/callback?code=abc&state=state")
    monkeypatch.setattr(auth.UpstoxClient, "exchange_code", lambda self, code: "new-private-token")
    auth.login(client.settings)
    values = dotenv_values(path)
    assert values["APP_ENV"] == "test"
    assert values["UPSTOX_ACCESS_TOKEN"] == "new-private-token"
    assert "new-private-token" not in capsys.readouterr().out
