"""Interactive OAuth.

Two capture modes, both state-checked:

* `login()` reads the redirected address from a hidden `getpass` prompt, so the
  authorization code never enters terminal scrollback or shell history.
* `login_with_listener()` runs a one-shot loopback HTTP server on the registered
  redirect URI and captures the callback directly from the browser. Nothing is
  typed, pasted or displayed. This is the preferred path when the registered
  redirect URI is a localhost address.

In both cases only `UPSTOX_ACCESS_TOKEN` is written to `.env`, and the token is
never printed.
"""

import getpass
import secrets
import socket
import time
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from dotenv import set_key

from app.broker.upstox import BASE_URL, BrokerError, UpstoxClient
from app.config.settings import PROJECT_ROOT, Settings


def authorization_url(settings: Settings, state: str) -> str:
    """Build the login URL from the user's registered app configuration."""
    uri = urlsplit(settings.upstox_redirect_uri)
    if (not all((settings.upstox_api_key, settings.upstox_api_secret, state))
            or uri.scheme not in {"https", "http"} or not uri.hostname
            or uri.fragment or uri.query or uri.username or uri.password):
        raise BrokerError("Set API key, secret, and a registered redirect URI without query/fragment in .env.")
    if uri.scheme == "http" and uri.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise BrokerError("HTTP redirect URIs are permitted only for localhost; otherwise use HTTPS.")
    return BASE_URL + "/login/authorization/dialog?" + urlencode({
        "response_type": "code", "client_id": settings.upstox_api_key,
        "redirect_uri": settings.upstox_redirect_uri, "state": state,
    })


def callback_code(callback: str, redirect_uri: str, state: str) -> str:
    """Reject wrong destinations, missing/duplicate values, and state mismatch."""
    actual, expected = urlsplit(callback), urlsplit(redirect_uri)
    if (actual.scheme, actual.netloc, actual.path) != (expected.scheme, expected.netloc, expected.path) or actual.fragment:
        raise BrokerError("Callback address does not match the registered redirect URI.")
    query = parse_qs(actual.query, keep_blank_values=True)
    states, codes = query.get("state", []), query.get("code", [])
    if len(states) != 1 or not secrets.compare_digest(states[0], state):
        raise BrokerError("OAuth state check failed. Start login again.")
    if "error" in query or len(codes) != 1 or not codes[0].strip():
        raise BrokerError("Login was denied or the callback has no unique authorization code.")
    return codes[0]


def login(settings: Settings) -> None:
    """Run one interactive login and save only the token to the project .env."""
    state = secrets.token_urlsafe(32)
    print("Open this URL in your browser and sign in directly with Upstox:")
    print(authorization_url(settings, state))
    print("Copy the complete redirected address from the browser, including code and state.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            callback = getpass.getpass("Paste callback URL (hidden): ")
        except getpass.GetPassWarning:
            raise BrokerError("A secure input terminal is required. Run login in VS Code's terminal.") from None
    code = callback_code(callback.strip(), settings.upstox_redirect_uri, state)
    with UpstoxClient(settings) as client:
        token = client.exchange_code(code)
    _save_token(token)


def _save_token(token: str) -> None:
    """Write only the token to the project .env, preserving every other entry."""
    try:
        set_key(str(PROJECT_ROOT / ".env"), "UPSTOX_ACCESS_TOKEN", token, quote_mode="always")
    except OSError:
        raise BrokerError("Token received but could not save .env. Check file permissions and log in again.") from None
    print("Access token saved to .env (not displayed).")
    print("Run: python main.py check-connection")
    print("A process-level UPSTOX_ACCESS_TOKEN overrides the saved token; clear it if stale.")


class _CallbackHandler(BaseHTTPRequestHandler):
    """Captures one OAuth redirect and shows the browser a plain confirmation."""

    captured: str | None = None
    expected_path: str = "/"

    def do_GET(self) -> None:  # noqa: N802 - name fixed by BaseHTTPRequestHandler
        path = urlsplit(self.path)
        if path.path != self.expected_path or not path.query:
            # Browsers also request /favicon.ico; ignore anything that is not
            # the callback so it does not consume the capture.
            self.send_response(404)
            self.end_headers()
            return

        type(self).captured = self.path
        body = (b"<!doctype html><meta charset='utf-8'>"
                b"<title>Upstox login</title>"
                b"<body style='font-family:system-ui;padding:2rem'>"
                b"<h2>Login captured</h2>"
                b"<p>You can close this tab and return to the terminal.</p>"
                b"<p>The callback was received. Check the terminal for token exchange confirmation.</p>"
                b"</body>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        # The default handler logs the full request line, which contains the
        # single-use authorization code. Suppress it entirely.
        return


def login_with_listener(settings: Settings, timeout_seconds: float = 300.0,
                        open_browser: bool = False) -> None:
    """Run one login, capturing the callback on a local one-shot HTTP server.

    Requires the registered redirect URI to be a loopback address, which is the
    only case where binding a local port is meaningful.
    """
    uri = urlsplit(settings.upstox_redirect_uri)
    if uri.scheme != "http" or uri.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise BrokerError(
            "The listener requires a loopback redirect URI such as "
            "http://127.0.0.1:5000/callback. Use 'python main.py login' to paste "
            "the callback instead.")
    port = uri.port or 80
    host = "127.0.0.1" if uri.hostname in {"localhost", "127.0.0.1"} else "::1"

    state = secrets.token_urlsafe(32)
    url = authorization_url(settings, state)

    handler = type("BoundCallbackHandler", (_CallbackHandler,),
                   {"captured": None, "expected_path": uri.path or "/"})

    try:
        server = HTTPServer((host, port), handler)
    except OSError as error:
        raise BrokerError(
            f"Cannot listen on {host}:{port}. Another process may be using the "
            f"port, or it may be blocked ({type(error).__name__})."
        ) from None

    server.timeout = 1.0
    print(f"Listening on {host}:{port}{uri.path} for the Upstox callback.")
    if open_browser:
        import webbrowser
        if not webbrowser.open(url):
            server.server_close()
            raise BrokerError("Could not open the browser. Run login --listen manually.")
        print("Upstox login opened in your browser. Complete sign-in there.", flush=True)
    else:
        print("Open this URL in your browser and sign in directly with Upstox:")
        print(url, flush=True)

    deadline = time.monotonic() + timeout_seconds
    try:
        while handler.captured is None:
            if time.monotonic() > deadline:
                raise BrokerError(
                    f"No callback received within {timeout_seconds:.0f} seconds. "
                    "Start the login again.")
            try:
                server.handle_request()
            except socket.timeout:  # pragma: no cover - platform dependent
                continue
    finally:
        server.server_close()

    callback = handler.captured or ""
    # Rebuild the absolute URL so the destination check has something to compare.
    absolute = f"{uri.scheme}://{uri.netloc}{callback}"
    code = callback_code(absolute, settings.upstox_redirect_uri, state)
    with UpstoxClient(settings) as client:
        token = client.exchange_code(code)
    _save_token(token)
