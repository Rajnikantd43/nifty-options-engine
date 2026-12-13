"""Upstox's documented, user-approved token request and narrow webhook receiver.

No PIN, OTP, order methods or response-body logging. The provider does not
document a webhook signature: trust is bounded by an outstanding request,
app/account binding, and an independent authenticated profile lookup.
"""
from dataclasses import replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import quote, urlsplit

from dotenv import set_key

from app.broker.upstox import BrokerError, UpstoxClient, BASE_URL_V3
from app.utils.time_utils import IST

CALLBACK_PATH = "/upstox/token"
MAX_BODY = 16384


def origin(value):
    p = urlsplit(value)
    if (p.scheme != "https" or not p.hostname or p.username or p.password
            or p.query or p.fragment or p.path not in ("", "/")
            or p.port not in (None, 443)):
        raise BrokerError("UPSTOX_NOTIFIER_ORIGIN must be a public HTTPS origin without a path.")
    if not (p.hostname.endswith((".ngrok-free.dev", ".ngrok-free.app", ".ngrok.app"))
            or relay_ip(p.hostname)):
        raise BrokerError("This launcher requires your ngrok static domain or the Azure relay's name.")
    return "https://" + p.hostname


AZURE_DNS = ".cloudapp.azure.com"


def relay_ip(hostname):
    """SSH host of the Azure relay VM for its notifier name, otherwise ''.

    '<label>.<region>.cloudapp.azure.com' (Azure's DNS name for the static IP; Upstox
    accepts it) -> the name itself; '203-0-113-63.sslip.io' -> '203.0.113.63'."""
    if hostname and hostname.endswith(AZURE_DNS):
        labels = hostname[: -len(AZURE_DNS)].split(".")
        ok = len(labels) == 2 and all(l and l.replace("-", "").isalnum() and l.isascii() for l in labels)
        return hostname if ok else ""
    if not hostname or not hostname.endswith(".sslip.io"):
        return ""
    parts = hostname[: -len(".sslip.io")].split("-")
    if len(parts) != 4 or not all(p.isdigit() and str(int(p)) == p and int(p) <= 255 for p in parts):
        return ""
    return ".".join(parts)


def milliseconds(value):
    try:
        result = float(value) / 1000
        if isinstance(value, bool) or not math.isfinite(result) or result <= 0:
            raise ValueError
        return result
    except (TypeError, ValueError, OverflowError):
        raise BrokerError("Invalid authorization timestamp.") from None


def expiry_boundary(now):
    local = datetime.fromtimestamp(now, IST)
    boundary = local.replace(hour=3, minute=30, second=0, microsecond=0)
    if boundary.timestamp() <= now:
        boundary += timedelta(days=1)
    return boundary.timestamp()


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(value, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def profile_user(settings, token):
    if not isinstance(token, str) or not token or len(token) > 8192 or any(c.isspace() for c in token):
        raise BrokerError("Invalid access token format.")
    with UpstoxClient(replace(settings, upstox_access_token=token)) as client:
        payload = client._request("GET", "/user/profile", headers={
            "Accept": "application/json", "Authorization": "Bearer " + token})
    data = payload.get("data", {})
    if (payload.get("status") != "success" or not isinstance(data, dict)
            or data.get("is_active") is not True
            or not isinstance(data.get("user_id"), str) or not data["user_id"]):
        raise BrokerError("Profile verification failed.")
    return data["user_id"]


class Renewal:
    def __init__(self, settings, expected_user, public_origin, env_path, state_path,
                 clock=time.time, verify=profile_user):
        self.settings, self.expected_user = settings, expected_user
        self.origin = origin(public_origin)
        self.env_path, self.state_path = Path(env_path), Path(state_path)
        self.clock, self.verify = clock, verify
        self.lock = threading.RLock()
        self.done = threading.Event()
        self.health_nonce = secrets.token_hex(16)
        self._requests = []
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        if not isinstance(self.state, dict):
            raise BrokerError("Renewal state is invalid; inspect it before restarting.")
        self.binding = hashlib.sha256(json.dumps([
            settings.upstox_api_key, expected_user, self.origin]).encode()).hexdigest()

    def save(self, **changes):
        self.state.update(changes, updated_at=self.clock())
        atomic_json(self.state_path, self.state)

    def request(self, client, retry=False):
        """No implicit POST retry. Persist intent before the network side effect."""
        with self.lock:
            now = self.clock()
            cycle = expiry_boundary(now)
            if not self.expected_user:
                raise BrokerError("Pin account identity with prepare before requesting approval.")
            if self.state and self.state.get("binding") != self.binding and not retry:
                raise BrokerError("Renewal app/account/domain changed; review and explicitly retry.")
            if self.state.get("cycle") == cycle and not retry:
                phase = self.state.get("phase")
                if phase == "VERIFIED":
                    self.done.set()
                    return "VERIFIED"
                if phase == "PENDING" and self.state.get("expires_at", 0) > now:
                    return "PENDING"
                raise BrokerError("A request was already attempted this cycle; explicit retry is required.")
            self.save(phase="REQUESTING", cycle=cycle, requested_at=now,
                      expires_at=cycle, accepted_digest=None, binding=self.binding,
                      verified_at=None, token_expires_at=None)
            try:
                result = client._request("POST", "/login/auth/token/request/" + quote(
                    self.settings.upstox_api_key, safe=""), base=BASE_URL_V3,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    json={"client_secret": self.settings.upstox_api_secret})
                data = result.get("data", {})
                if result.get("status") != "success" or not isinstance(data, dict):
                    raise BrokerError("Token request failed.")
                if data.get("notifier_url") != self.origin + CALLBACK_PATH:
                    raise BrokerError("Registered notifier URL differs from this receiver. Do not approve; correct it first.")
                expires = milliseconds(data.get("authorization_expiry"))
                if not now < expires <= cycle + 60:
                    raise BrokerError("Unexpected authorization expiry.")
                self.save(phase="PENDING", expires_at=min(expires, cycle))
                return "PENDING"
            except Exception:
                self.save(phase="REQUEST_FAILED")
                raise

    def accept(self, payload):
        with self.lock:
            now = self.clock()
            self._requests = [t for t in self._requests if now - t < 60]
            if len(self._requests) >= 12:
                return 429
            self._requests.append(now)
            if not isinstance(payload, dict):
                return 400
            if self.state.get("binding") != self.binding:
                return 409
            if (payload.get("client_id") != self.settings.upstox_api_key
                    or payload.get("user_id") != self.expected_user
                    or payload.get("token_type") != "Bearer"
                    or payload.get("message_type") != "access_token"):
                return 403
            token = payload.get("access_token")
            if not isinstance(token, str) or not token or len(token) > 8192 or any(c.isspace() for c in token):
                return 400
            digest = hashlib.sha256(token.encode()).hexdigest()
            if (self.state.get("phase") == "VERIFIED" and
                    self.state.get("accepted_digest") == digest):
                return 200
            if self.state.get("phase") != "PENDING" or now >= self.state.get("expires_at", 0):
                return 409
            try:
                issued = milliseconds(payload.get("issued_at"))
                expires = milliseconds(payload.get("expires_at"))
            except BrokerError:
                return 400
            if not (self.state["requested_at"] - 5 <= issued <= now + 5
                    and now < expires <= self.state["cycle"] + 60 and issued < expires):
                return 400
            try:
                if self.verify(self.settings, token) != self.expected_user:
                    return 403
                # dotenv's rewrite uses a temporary file and atomic replacement;
                # unrelated entries are preserved. Never print the received token.
                set_key(str(self.env_path), "UPSTOX_ACCESS_TOKEN", token, quote_mode="always")
                self.save(phase="VERIFIED", accepted_digest=digest,
                          token_expires_at=expires, verified_at=now)
                self.done.set()
                return 200
            except BrokerError:
                return 503
            except OSError:
                return 503


def read_chunked(stream):
    """Decode a chunked body; None when it exceeds MAX_BODY. Malformed input raises ValueError."""
    body = b""
    while True:
        line = stream.readline(64)
        if not line.endswith(b"\r\n"):
            raise ValueError("bad chunk header")
        size = int(line.split(b";", 1)[0].strip(), 16)
        if size < 0:
            raise ValueError("bad chunk size")
        if size == 0:
            break
        if len(body) + size > MAX_BODY:
            return None
        chunk = stream.read(size)
        if len(chunk) != size or stream.read(2) != b"\r\n":
            raise ValueError("short chunk")
        body += chunk
    for _ in range(16):                       # trailers end with an empty line
        if stream.readline(1024) in (b"\r\n", b""):
            break
    else:
        raise ValueError("too many trailers")
    if not body:
        raise ValueError("empty body")
    return body


def make_server(renewal, port=8766):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *_args):
            pass

        def reply(self, status, value):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200 if self.path == "/health" else 404,
                       {"receiver": renewal.health_nonce} if self.path == "/health" else {})

        def do_POST(self):
            if self.path != CALLBACK_PATH:
                return self.reply(404, {})
            try:
                if self.headers.get("Content-Encoding"):
                    return self.reply(400, {})
                lengths = self.headers.get_all("Content-Length", [])
                encodings = self.headers.get_all("Transfer-Encoding", [])
                if encodings:
                    # 7 Nov: webhook senders may stream the callback; chunked only, never with a length.
                    if lengths or [e.strip().lower() for e in encodings] != ["chunked"]:
                        return self.reply(400, {})
                    body = read_chunked(self.rfile)
                    if body is None:
                        return self.reply(413, {})
                else:
                    if len(lengths) != 1:
                        return self.reply(400, {})
                    size = int(lengths[0])
                    if not 0 < size <= MAX_BODY:
                        return self.reply(413, {})
                    body = None
                if self.headers.get_content_type() != "application/json":
                    return self.reply(415, {})
                payload = json.loads(body if body is not None else self.rfile.read(size))
                status = renewal.accept(payload)
            except (ValueError, OSError):
                status = 400
            except Exception:
                # HTTPServer would otherwise print an exception with local state.
                status = 503
            self.reply(status, {"accepted": status == 200})

    class Server(HTTPServer):
        def handle_error(self, *_args):
            pass
    return Server(("127.0.0.1", port), Handler)
