"""Phone-approved renewal. Run with python -m scripts.upstox_phone_auth."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

import requests
from dotenv import dotenv_values, set_key

from app.broker.phone_auth import Renewal, make_server, origin, profile_user, relay_ip, CALLBACK_PATH
from app.broker.upstox import BrokerError, UpstoxClient
from app.config.runtime_paths import data_root
from app.config.settings import PROJECT_ROOT, load_settings
from app.utils.session_lock import SessionLock
from app.utils.time_utils import IST
from datetime import datetime

# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
STATE = data_root() / "phone_auth" / "status.json"
ENV = PROJECT_ROOT / ".env"
NGROK = data_root() / "tools" / "ngrok.exe"
# 7 Nov: Azure relay VM (Caddy HTTPS on <ip>.sslip.io -> its localhost:8766) replaces ngrok.
RELAY_KEY = Path.home() / ".ssh" / "azure_orders"
RELAY_USER = "orders"


def configuration():
    values = dict(dotenv_values(ENV, interpolate=False))
    values.update(os.environ)
    # A stale inherited token otherwise overrides every successful .env refresh.
    if os.environ.get("UPSTOX_ACCESS_TOKEN"):
        raise BrokerError("Remove the process-level UPSTOX_ACCESS_TOKEN override before phone renewal.")
    return values, load_settings()


def prepare():
    values, settings = configuration()
    # Bind to the currently authenticated account, never a webhook-supplied ID.
    user = profile_user(settings, settings.upstox_access_token)
    pinned = values.get("UPSTOX_NOTIFIER_USER_ID")
    if pinned and pinned != user:
        raise BrokerError("Pinned account differs from current login. Review configuration manually.")
    set_key(str(ENV), "UPSTOX_NOTIFIER_USER_ID", user, quote_mode="always")
    print("Account identity verified and pinned locally (not displayed).")
    if values.get("UPSTOX_NOTIFIER_ORIGIN"):
        print("Register this as the Upstox app's Notifier Webhook Endpoint:")
        print(origin(values["UPSTOX_NOTIFIER_ORIGIN"]) + CALLBACK_PATH)
    else:
        print("Still needed: NGROK_AUTHTOKEN and UPSTOX_NOTIFIER_ORIGIN in .env.")


def ngrok_process(values, public_origin):
    if not NGROK.is_file() or not values.get("NGROK_AUTHTOKEN"):
        raise BrokerError("Install ngrok and configure NGROK_AUTHTOKEN locally first.")
    config = STATE.parent / "ngrok.yml"
    config.parent.mkdir(parents=True, exist_ok=True)
    # This file contains NO credentials. Environment supplies the agent token.
    config.write_text('version: "2"\nweb_addr: false\nlog: false\n', encoding="utf-8")
    child_env = dict(os.environ)
    child_env["NGROK_AUTHTOKEN"] = values["NGROK_AUTHTOKEN"]
    # Do not pass app credentials or broker tokens to the tunnel subprocess.
    for key in tuple(child_env):
        if key.startswith(("UPSTOX_", "OPENAI_", "ANTHROPIC_", "SMTP_")):
            child_env.pop(key)
    return subprocess.Popen([str(NGROK), "http", "http://127.0.0.1:8766",
                             "--url", public_origin, "--inspect=false", "--config", str(config)],
                            env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def relay_process(public_origin):
    """Reverse SSH tunnel: the relay VM's localhost:8766 -> this receiver. Key login only."""
    host = relay_ip(public_origin.removeprefix("https://"))
    if not host or not RELAY_KEY.is_file():
        raise BrokerError("Azure relay SSH key is missing; no approval requested.")
    try:
        ip = socket.gethostbyname(host)   # known_hosts holds the VM by its static IP
    except OSError:
        raise BrokerError("Azure relay name does not resolve; no approval requested.") from None
    child_env = {k: v for k, v in os.environ.items()
                 if not k.startswith(("UPSTOX_", "OPENAI_", "ANTHROPIC_", "SMTP_", "NGROK_"))}
    return subprocess.Popen(["ssh", "-i", str(RELAY_KEY), "-N", "-R", "127.0.0.1:8766:127.0.0.1:8766",
                             "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes",
                             "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                             "-o", "ConnectTimeout=20", f"{RELAY_USER}@{ip}"],
                            env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def public_health(public_origin, nonce):
    try:
        with requests.get(public_origin + "/health", timeout=(3, 5), allow_redirects=False,
                          headers={"ngrok-skip-browser-warning": "1"}) as response:
            return response.status_code == 200 and response.json() == {"receiver": nonce}
    except (requests.RequestException, ValueError):
        return False


def run(retry=False, wait_seconds=43200):
    values, settings = configuration()
    endpoint = origin(values.get("UPSTOX_NOTIFIER_ORIGIN", ""))
    if not values.get("UPSTOX_NOTIFIER_USER_ID"):
        raise BrokerError("Run prepare once using your authenticated account first.")
    if not settings.upstox_api_key or not settings.upstox_api_secret:
        raise BrokerError("Upstox app credentials are missing.")
    lock = SessionLock(STATE.parent / "receiver.lock")
    if not lock.acquire():
        raise BrokerError("A phone renewal receiver is already running.")
    server = tunnel = worker = None
    try:
        renewal = Renewal(settings, values["UPSTOX_NOTIFIER_USER_ID"], endpoint, ENV, STATE)
        server = make_server(renewal)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        relay = bool(relay_ip(endpoint.removeprefix("https://")))
        tunnel = relay_process(endpoint) if relay else ngrok_process(values, endpoint)
        for _ in range(12):
            if tunnel.poll() is not None:
                raise BrokerError(("Azure relay tunnel failed to start (is the VM running?)" if relay else
                                   "ngrok failed to start. Check account/domain configuration")
                                  + "; no approval requested.")
            if public_health(endpoint, renewal.health_nonce):
                break
            time.sleep(2)
        else:
            raise BrokerError("Public receiver health check failed; no approval requested.")
        with UpstoxClient(settings) as client:
            phase = renewal.request(client, retry=retry)
        if phase == "VERIFIED":
            print("This renewal cycle already completed; no duplicate request sent.", flush=True)
            return 0
        print("Approval requested. Approve on your phone in Upstox; waiting for verified callback.", flush=True)
        deadline = min(time.time() + wait_seconds, renewal.state["expires_at"])
        while time.time() < deadline and not renewal.done.wait(1):
            if tunnel.poll() is not None:
                # Leave PENDING durable: restart resumes it without a second request.
                raise BrokerError("Tunnel stopped; restart this command to resume the pending request.")
        if not renewal.done.is_set():
            print("Approval wait ended without a verified callback. Existing token was preserved.", flush=True)
            return 2
        print("Token saved; account verified. Collector credential reload is automatic; source recovery still needs observation.", flush=True)
        # Allow an immediate provider delivery retry to receive its idempotent ACK.
        time.sleep(3)
        return 0
    finally:
        if tunnel is not None and tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel.kill()
                tunnel.wait(timeout=5)
        if server is not None:
            if worker is not None:
                server.shutdown()
            server.server_close()
        lock.release()


def token_valid():
    """True when .env already holds a live token for the pinned account (laptop login or an
    earlier approval); the scheduled run then sends no phone request. Read-only profile call."""
    values, settings = configuration()
    pinned = values.get("UPSTOX_NOTIFIER_USER_ID")
    if not pinned or not settings.upstox_access_token:
        return False
    try:
        return profile_user(settings, settings.upstox_access_token) == pinned
    except BrokerError:
        return False


def session_today(now=None):
    """True when the exchange calendar the engine uses has a session still to come today
    (special weekend sessions included, exchange holidays excluded). Market timings are a
    public endpoint, so this works before renewal; with no calendar it falls back to weekdays."""
    from app.market_data.session import MarketCalendar
    _, settings = configuration()
    now = now or datetime.now(IST)
    client = UpstoxClient(settings)
    try:
        window = MarketCalendar(settings, client).window(now.date())
    finally:
        client.session.close()
    if "unavailable" in window.source:
        return now.weekday() < 5
    return window.is_trading_day and now < window.close_at


def status():
    if not STATE.exists():
        print("NOT_CONFIGURED: no phone approval run recorded.")
        return
    state = json.loads(STATE.read_text())
    print(json.dumps({k: state.get(k) for k in (
        "phase", "updated_at", "requested_at", "expires_at", "verified_at", "token_expires_at")}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "run", "status", "check", "session"))
    parser.add_argument("--retry-request", action="store_true",
                        help="Explicitly send another approval notification after a failed attempt.")
    parser.add_argument("--scheduled", action="store_true", help="Skip runs before 03:31 IST.")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare()
        elif args.command == "status":
            status()
        elif args.command == "check":
            if token_valid():
                print("TOKEN_VALID: current token works; no phone request needed.")
                return 0
            print("TOKEN_NEEDED")
            return 3
        elif args.command == "session":
            if session_today():
                print("SESSION_TODAY")
                return 0
            print("NO_SESSION: exchange closed today; no phone request.")
            return 4
        else:
            local = datetime.now(IST)
            if args.scheduled and (local.hour, local.minute) < (3, 31):
                print("Before daily 03:31 renewal window; skipped.")
                return 0
            return run(retry=args.retry_request)
        return 0
    except BrokerError as error:
        print(str(error), flush=True)
        return 1
    except Exception:
        # Never print configuration values, HTTP response bodies or traceback locals.
        print("Phone renewal failed locally; inspect configuration and sanitized status.", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
