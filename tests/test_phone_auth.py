"""Synthetic credentials, temporary .env only; no live approval or provider calls."""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.broker.phone_auth import Renewal, expiry_boundary, make_server, origin
from app.broker.upstox import BrokerError
from app.config.settings import Settings

NOW = 1792530000.0
ORIGIN = "https://example.ngrok-free.dev"


@pytest.fixture
def flow(tmp_path):
    env = tmp_path / ".env"
    env.write_text("UPSTOX_ACCESS_TOKEN='old'\nAI_REQUIRED=true\nENABLE_LIVE_TRADING=false\n")
    verify = Mock(return_value="account")
    return Renewal(Settings(upstox_api_key="app", upstox_api_secret="secret"),
                   "account", ORIGIN, env, tmp_path / "status.json", clock=lambda: NOW, verify=verify)


def client():
    c = Mock()
    c._request.return_value = {"status": "success", "data": {
        "authorization_expiry": str(int(expiry_boundary(NOW) * 1000)),
        "notifier_url": ORIGIN + "/upstox/token"}}
    return c


def payload():
    return {"client_id": "app", "user_id": "account", "access_token": "synthetic-token",
            "token_type": "Bearer", "message_type": "access_token",
            "issued_at": NOW * 1000, "expires_at": expiry_boundary(NOW) * 1000}


def test_request_is_bounded_and_duplicate_restart_resumes_without_post(flow):
    c = client()
    assert flow.request(c) == "PENDING"
    assert c._request.call_args.args == ("POST", "/login/auth/token/request/app")
    assert c._request.call_args.kwargs["json"] == {"client_secret": "secret"}
    reloaded = Renewal(flow.settings, "account", ORIGIN, flow.env_path, flow.state_path, clock=lambda: NOW)
    assert reloaded.request(c) == "PENDING"
    assert c._request.call_count == 1
    assert "secret" not in flow.state_path.read_text()


def test_callback_verifies_then_saves_preserving_other_settings_and_idempotency(flow):
    flow.request(client())
    assert flow.accept(payload()) == 200
    assert flow.done.is_set()
    text = flow.env_path.read_text()
    assert "synthetic-token" in text and "AI_REQUIRED=true" in text and "ENABLE_LIVE_TRADING=false" in text
    assert flow.accept(payload()) == 200
    assert flow.verify.call_count == 1
    assert "synthetic-token" not in flow.state_path.read_text()
    assert flow.request(client()) == "VERIFIED"


@pytest.mark.parametrize("change", [
    {"client_id": "other"}, {"user_id": "other"}, {"token_type": "Other"},
    {"message_type": "order"}, {"access_token": "bad token"},
    {"issued_at": (NOW + 600) * 1000}, {"issued_at": (NOW - 600) * 1000},
    {"expires_at": (NOW - 1) * 1000}, {"expires_at": (NOW + 3 * 86400) * 1000},
    {"issued_at": float("nan")}, {"expires_at": None},
])
def test_invalid_callbacks_never_replace_token(flow, change):
    flow.request(client())
    before = flow.env_path.read_bytes()
    assert flow.accept(dict(payload(), **change)) in (400, 403, 503)
    assert flow.env_path.read_bytes() == before
    flow.verify.assert_not_called()


def test_unrequested_or_expired_callback_rejected(flow):
    assert flow.accept(payload()) == 409
    flow.request(client())
    flow.clock = lambda: expiry_boundary(NOW) + 1
    assert flow.accept(payload()) == 409
    flow.verify.assert_not_called()


def test_valid_looking_payload_from_other_account_cannot_replace_token(flow):
    flow.request(client())
    flow.verify.return_value = "someone-else"
    assert flow.accept(payload()) == 403
    assert "synthetic-token" not in flow.env_path.read_text()


def test_transient_profile_failure_allows_delivery_retry(flow):
    flow.request(client())
    flow.verify.side_effect = [BrokerError("temporary"), "account"]
    assert flow.accept(payload()) == 503
    assert flow.state["phase"] == "PENDING"
    assert flow.accept(payload()) == 200


def test_wrong_notifier_or_ambiguous_post_is_latched(flow):
    c = client()
    c._request.return_value["data"]["notifier_url"] = "https://wrong.invalid/upstox/token"
    with pytest.raises(BrokerError, match="differs"):
        flow.request(c)
    assert flow.accept(payload()) == 409
    with pytest.raises(BrokerError, match="already attempted"):
        flow.request(client())
    assert flow.request(client(), retry=True) == "PENDING"


def test_connection_failure_not_automatically_retried(flow):
    c = client()
    c._request.side_effect = BrokerError("network")
    with pytest.raises(BrokerError):
        flow.request(c)
    assert flow.state["phase"] == "REQUEST_FAILED"
    assert c._request.call_count == 1


def test_changed_account_or_domain_cannot_resume_old_request(flow):
    flow.request(client())
    changed = Renewal(flow.settings, "other", ORIGIN, flow.env_path, flow.state_path, clock=lambda: NOW)
    with pytest.raises(BrokerError, match="changed"):
        changed.request(client())
    assert changed.accept(dict(payload(), user_id="other")) == 409


def test_profile_verification_is_read_only_and_checks_active_identity(monkeypatch):
    from app.broker import phone_auth
    with_client = Mock()
    with_client._request.return_value = {"status": "success", "data": {"is_active": True, "user_id": "account"}}
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=with_client)
    factory.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(phone_auth, "UpstoxClient", factory)
    assert phone_auth.profile_user(Settings(), "synthetic-token") == "account"
    assert with_client._request.call_args.args == ("GET", "/user/profile")
    with_client._request.return_value["data"]["is_active"] = False
    with pytest.raises(BrokerError, match="verification"):
        phone_auth.profile_user(Settings(), "synthetic-token")


def test_tunnel_command_disables_inspection_and_contains_no_secrets(tmp_path, monkeypatch):
    from scripts import upstox_phone_auth as cli
    binary = tmp_path / "ngrok.exe"
    binary.touch()
    monkeypatch.setattr(cli, "NGROK", binary)
    monkeypatch.setattr(cli, "STATE", tmp_path / "status.json")
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "inherited-broker-token")
    launch = Mock()
    monkeypatch.setattr(cli.subprocess, "Popen", launch)
    cli.ngrok_process({"NGROK_AUTHTOKEN": "synthetic-ngrok-token"}, ORIGIN)
    args, kwargs = launch.call_args
    assert "--inspect=false" in args[0] and "http://127.0.0.1:8766" in args[0]
    assert "synthetic-ngrok-token" not in str(args)
    assert "UPSTOX_ACCESS_TOKEN" not in kwargs["env"]
    assert "web_addr: false" in (tmp_path / "ngrok.yml").read_text()
    assert "synthetic-ngrok-token" not in (tmp_path / "ngrok.yml").read_text()


def test_public_health_requires_exact_receiver_and_never_follows_redirects(monkeypatch):
    from scripts import upstox_phone_auth as cli
    response = Mock(status_code=200)
    response.json.return_value = {"receiver": "nonce"}
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    get = Mock(return_value=response)
    monkeypatch.setattr(cli.requests, "get", get)
    assert cli.public_health(ORIGIN, "nonce")
    assert get.call_args.kwargs["allow_redirects"] is False
    response.json.return_value = {"receiver": "other"}
    assert not cli.public_health(ORIGIN, "nonce")


def test_scheduler_requires_live_verification_and_uses_0745_ist():
    from app.config.settings import PROJECT_ROOT
    source = (PROJECT_ROOT / "scripts/install_phone_auth_schedule.ps1").read_text()
    assert "-Daily -At '07:45'" in source   # 7 Nov: Azure relay VM runs only from the morning
    assert "India Standard Time" in source
    assert "$state.phase -ne 'VERIFIED'" in source
    assert "-WakeToRun" in source and "-MultipleInstances IgnoreNew" in source
    assert "-LogonType Interactive" in source


def test_rate_limit_does_not_call_broker(flow):
    flow.request(client())
    for _ in range(12):
        assert flow.accept({}) == 403
    assert flow.accept(payload()) == 429
    flow.verify.assert_not_called()


@pytest.mark.parametrize("url", ["http://example.ngrok-free.dev", "https://localhost", "https://x.ngrok-free.dev/path",
    "https://user:password@x.ngrok-free.dev", "https://x.ngrok-free.dev?token=x"])
def test_origin_rejects_bad_endpoint(url):
    with pytest.raises(BrokerError):
        origin(url)


def test_origin_accepts_azure_relay_name_only_for_a_real_ip():
    assert origin("https://203-0-113-63.sslip.io") == "https://203-0-113-63.sslip.io"
    azure = "https://token-relay.example-region.cloudapp.azure.com"
    assert origin(azure) == azure
    for url in ("https://cloudapp.azure.com", "https://a.b.c.cloudapp.azure.com", "https://x.cloudapp.azure.com",
                "https://evil.sslip.io", "https://1-2-3.sslip.io", "https://203-0-113-063.sslip.io",
                "https://203-0-113-256.sslip.io", "http://203-0-113-63.sslip.io",
                "https://203-0-113-63.sslip.io/upstox/token"):
        with pytest.raises(BrokerError):
            origin(url)


def test_relay_tunnel_is_reverse_localhost_only_and_carries_no_secrets(tmp_path, monkeypatch):
    from scripts import upstox_phone_auth as cli
    key = tmp_path / "azure_orders"
    key.touch()
    monkeypatch.setattr(cli, "RELAY_KEY", key)
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "inherited-broker-token")
    monkeypatch.setenv("UPSTOX_API_SECRET", "inherited-secret")
    launch = Mock()
    monkeypatch.setattr(cli.subprocess, "Popen", launch)
    monkeypatch.setattr(cli.socket, "gethostbyname", lambda host: "203.0.113.63")
    cli.relay_process("https://token-relay.example-region.cloudapp.azure.com")
    args, kwargs = launch.call_args
    assert args[0][-1] == "orders@203.0.113.63"
    assert args[0][args[0].index("-R") + 1] == "127.0.0.1:8766:127.0.0.1:8766"
    assert "BatchMode=yes" in args[0] and "ExitOnForwardFailure=yes" in args[0]
    assert not any(k.startswith("UPSTOX_") for k in kwargs["env"])
    assert "inherited" not in str(args)


def test_relay_without_key_requests_nothing(tmp_path, monkeypatch):
    from scripts import upstox_phone_auth as cli
    monkeypatch.setattr(cli, "RELAY_KEY", tmp_path / "missing")
    launch = Mock()
    monkeypatch.setattr(cli.subprocess, "Popen", launch)
    with pytest.raises(BrokerError):
        cli.relay_process("https://203-0-113-63.sslip.io")
    launch.assert_not_called()


def test_ist_expiry_boundary():
    from datetime import datetime
    from app.utils.time_utils import IST
    before = datetime(2026, 10, 21, 0, 53, tzinfo=IST).timestamp()
    after = datetime(2026, 10, 21, 3, 31, tzinfo=IST).timestamp()
    assert datetime.fromtimestamp(expiry_boundary(before), IST).isoformat() == "2026-10-21T03:30:00+05:30"
    assert datetime.fromtimestamp(expiry_boundary(after), IST).isoformat() == "2026-10-22T03:30:00+05:30"


def test_http_surface_has_no_secret_or_file_routes(flow, capsys):
    flow.request(client())
    server = make_server(flow, port=0)
    class Socket:
        def __init__(self, raw):
            self.input = io.BytesIO(raw)
            self.output = b""
        def settimeout(self, _value):
            pass
        def makefile(self, *_args):
            return self.input
        def sendall(self, value):
            self.output += value
    def request(method, path, body=b"", content_type="application/json"):
        raw = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: {content_type}\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        sock = Socket(raw)
        server.RequestHandlerClass(sock, ("127.0.0.1", 123), server)
        return int(sock.output.split()[1]), sock.output.split(b"\r\n\r\n", 1)[1]
    try:
        assert request("GET", "/.env")[0] == 404
        assert json.loads(request("GET", "/health")[1]) == {"receiver": flow.health_nonce}
        assert request("POST", "/upstox/token", b"{}", "text/plain")[0] == 415
        assert request("POST", "/upstox/token", b"x" * 17000)[0] == 413
        assert json.loads(request("POST", "/upstox/token", json.dumps(payload()).encode())[1]) == {"accepted": True}
        assert "synthetic-token" not in capsys.readouterr().out
    finally:
        server.server_close()


def test_chunked_callback_is_decoded_with_the_same_limits(flow):
    flow.request(client())
    server = make_server(flow, port=0)
    class Socket:
        def __init__(self, raw):
            self.input, self.output = io.BytesIO(raw), b""
        def settimeout(self, _value):
            pass
        def makefile(self, *_args):
            return self.input
        def sendall(self, value):
            self.output += value
    def post(body, extra=""):
        raw = ("POST /upstox/token HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
               + extra + "\r\n").encode() + body
        sock = Socket(raw)
        server.RequestHandlerClass(sock, ("127.0.0.1", 1), server)
        return int(sock.output.split()[1])
    def chunks(data, size=7):
        parts = [data[i:i + size] for i in range(0, len(data), size)]
        return b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in parts) + b"0\r\n\r\n"
    good = json.dumps(payload()).encode()
    try:
        assert post(chunks(b"x" * 17000, size=4096), "Transfer-Encoding: chunked\r\n") == 413
        assert post(chunks(good), "Transfer-Encoding: chunked\r\nContent-Length: 5\r\n") == 400
        assert post(chunks(good), "Transfer-Encoding: gzip, chunked\r\n") == 400
        assert post(b"zz\r\n{}\r\n0\r\n\r\n", "Transfer-Encoding: chunked\r\n") == 400
        assert post(b"9\r\n{}\r\n", "Transfer-Encoding: chunked\r\n") == 400
        flow.verify.assert_not_called()
        assert post(chunks(good), "Transfer-Encoding: chunked\r\n") == 200
    finally:
        server.server_close()


def test_chunked_reader_rejects_oversize_before_reading_it():
    from app.broker.phone_auth import read_chunked, MAX_BODY
    assert read_chunked(io.BytesIO(b"%x\r\n" % (MAX_BODY + 1))) is None
    assert read_chunked(io.BytesIO(b"2\r\n{}\r\n0\r\n\r\n")) == b"{}"


def test_valid_token_from_either_path_skips_the_phone_request(monkeypatch):
    from scripts import upstox_phone_auth as cli
    settings = SimpleNamespace(upstox_access_token="laptop-login-token")
    monkeypatch.setattr(cli, "configuration", lambda: ({"UPSTOX_NOTIFIER_USER_ID": "U1"}, settings))
    monkeypatch.setattr(cli, "profile_user", lambda s, token: "U1")
    assert cli.token_valid()
    monkeypatch.setattr(cli, "profile_user", lambda s, token: "OTHER")
    assert not cli.token_valid()
    def expired(s, token):
        raise BrokerError("expired")
    monkeypatch.setattr(cli, "profile_user", expired)
    assert not cli.token_valid()
    settings.upstox_access_token = ""
    assert not cli.token_valid()


def test_scheduled_launcher_checks_token_before_vm_and_request():
    from app.config.settings import PROJECT_ROOT
    source = (PROJECT_ROOT / "scripts/run_phone_auth.ps1").read_text()
    check, vm, run = (source.index("upstox_phone_auth check"), source.index("vm start"),
                      source.index("upstox_phone_auth run --scheduled"))
    session = source.index("upstox_phone_auth session")
    assert session < check < vm < run
    assert "-eq 4) { exit 0 }" in source
    assert "'Saturday', 'Sunday'" not in source
    assert source.index("$ErrorActionPreference = 'Continue'") < session


def test_phone_request_follows_the_exchange_calendar(monkeypatch):
    from datetime import datetime
    from app.market_data import session as cal
    from app.market_data.session import SessionWindow
    from app.utils.time_utils import IST
    from scripts import upstox_phone_auth as cli
    monkeypatch.setattr(cli, "configuration", lambda: ({}, Settings()))
    monkeypatch.setattr(cli, "UpstoxClient", lambda s: SimpleNamespace(session=Mock()))
    sunday = datetime(2026, 11, 8, 7, 45, tzinfo=IST)
    monday = datetime(2026, 11, 9, 7, 45, tzinfo=IST)
    def calendar(trading, source="broker timings", close_hour=15):
        def window(self, day):
            return SessionWindow(day, datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST),
                                 datetime(day.year, day.month, day.day, close_hour, 30, tzinfo=IST),
                                 trading, source)
        monkeypatch.setattr(cal.MarketCalendar, "window", window)
    calendar(True)                      # Muhurat: weekend special session
    assert cli.session_today(sunday)
    calendar(False, "broker holiday list")
    assert not cli.session_today(monday)
    calendar(True, close_hour=7)        # session already over
    assert not cli.session_today(monday)
    calendar(False, "configured times (broker calendar unavailable)")
    assert cli.session_today(monday) and not cli.session_today(sunday)


def test_scheduled_tasks_run_headless_not_in_windows_terminal():
    """9 Nov: a plain powershell.exe task opened a Windows Terminal window that leaked RAM."""
    from app.config.settings import PROJECT_ROOT
    source = (PROJECT_ROOT / "scripts/install_phone_auth_schedule.ps1").read_text()
    assert "-Execute 'conhost.exe'" in source and "--headless powershell.exe" in source
