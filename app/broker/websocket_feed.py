"""Upstox Market Data Feed **V3** WebSocket client.

Market Data Feed V2 is discontinued and is deliberately not implemented.

Protocol facts this implementation relies on, from the official V3 docs:

* The wss:// endpoint is obtained from `GET /v3/feed/market-data-feed/authorize`
  and carries a single-use `code`. It is re-fetched on every reconnect and is
  never logged.
* Request messages (`sub`, `unsub`, `change_mode`) must be sent as **binary**
  frames, not text.
* Responses are Protobuf-encoded `FeedResponse` messages.
* The server sends ping frames to keep the connection alive; the client library
  answers them automatically.

Threading model: one background daemon thread owns the socket. Callbacks are
invoked on that thread, so consumers must be thread-safe — `MarketState` is.
The main thread never blocks on the feed.
"""

import json
import random
import threading
import uuid
import time
from datetime import datetime
from typing import Callable, Iterable

from app.broker.proto_decode import ProtoDecodeError, decode_feed_response
from app.broker.upstox import BrokerAuthError, BrokerError, UpstoxClient
from app.config.settings import Settings
from app.market_data.models import FeedState, Tick
from app.market_data.normalize import segment_statuses, ticks_from_response
from app.utils.logging import get_logger
from app.utils.time_utils import age_seconds, now_ist

LOGGER = get_logger("feed")

TickHandler = Callable[[Tick], None]
StatusHandler = Callable[[dict[str, str]], None]

_INITIAL_BACKOFF_SECONDS = 1.0
_MAX_SUBSCRIPTION_BATCH = 100
# A connection that is "up" but delivers nothing is half-open. On 2026-10-14 (10:12,
# 11:48) the library's own ping thread was itself blocked and needed ~2.5 min to
# notice. The watchdog aborts the raw socket instead (WebSocket.abort shuts it down
# without the library's send lock), so the normal reconnect loop takes over.
SILENT_RECONNECT_SECONDS = 30.0
WATCHDOG_INTERVAL_SECONDS = 5.0
MIN_ABORT_SPACING_SECONDS = 60.0
# A subscription send may never hold the caller (the trading main loop) longer than this.
SEND_TIMEOUT_SECONDS = 5.0


class MarketFeed:
    """Owns one V3 feed connection, its subscriptions, and its health."""

    def __init__(
        self,
        settings: Settings,
        client: UpstoxClient,
        on_tick: TickHandler | None = None,
        on_status: StatusHandler | None = None,
        on_frame=None,
    ) -> None:
        self.settings = settings
        self.client = client
        self._on_tick = on_tick
        self._on_status = on_status
        # Research tap (order-flow recorder): receives each decoded frame. Called
        # through _safe, so a failure there can never disturb tick handling.
        self._on_frame = on_frame

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket = None  # websocket.WebSocketApp

        # Desired subscriptions, replayed verbatim after every reconnect.
        self._desired: dict[str, str] = {}
        self._state = FeedState.DISCONNECTED
        self._last_tick_at: datetime | None = None
        self._last_frame_at: datetime | None = None
        self._connected_at: datetime | None = None
        self._reconnects = 0
        self._decode_errors = 0
        self._last_error = ""
        self._segment_status: dict[str, str] = {}
        self._watchdog: threading.Thread | None = None
        self._last_abort_at: datetime | None = None
        self._aborts = 0
        self._send_gate = threading.BoundedSemaphore(1)
        self._callback_max_seconds = 0.0
        self._callback_slow_count = 0
        self._receive_gap_max = 0.0
        self._last_receive_mono = None
        self._tick_lag_max = 0.0
        self._future_ticks = 0
        self._out_of_order_ticks = 0
        self._instrument_times = {}
        self._socket_errors = {}

    # ------------------------------------------------------------------ status

    @property
    def state(self) -> FeedState:
        """Current state, downgraded to STALE when data has stopped flowing."""
        with self._lock:
            if self._state is FeedState.CONNECTED:
                if age_seconds(self._last_frame_at) > self.settings.feed.stale_seconds:
                    return FeedState.STALE
            return self._state

    @property
    def last_tick_at(self) -> datetime | None:
        with self._lock:
            return self._last_tick_at

    @property
    def reconnect_count(self) -> int:
        with self._lock:
            return self._reconnects

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def segment_status(self) -> dict[str, str]:
        with self._lock:
            return dict(self._segment_status)

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def _set_state(self, state: FeedState, error: str = "") -> None:
        with self._lock:
            self._state = state
            if error:
                self._last_error = error

    # -------------------------------------------------------------- lifecycle

    def start(self, subscriptions: dict[str, str] | None = None) -> None:
        """Begin connecting in the background. Returns immediately."""
        if subscriptions:
            with self._lock:
                self._desired.update(subscriptions)
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_forever, name="upstox-feed", daemon=True)
        self._thread.start()
        if self._watchdog is None or not self._watchdog.is_alive():
            self._watchdog = threading.Thread(target=self._watch, name="upstox-feed-watchdog", daemon=True)
            self._watchdog.start()

    # --------------------------------------------------------------- watchdog
    def _watch(self) -> None:
        while not self._stop.wait(WATCHDOG_INTERVAL_SECONDS):
            try:
                self.check_silence(now_ist())
            except Exception:                       # the watchdog must never die
                LOGGER.exception("Feed watchdog check failed")

    def check_silence(self, now: datetime) -> bool:
        """Abort a connected socket that has delivered no frame for too long."""
        if not self._connected.is_set():
            return False
        with self._lock:
            last_frame, last_abort = self._last_frame_at, self._last_abort_at
        if last_frame is None or (now - last_frame).total_seconds() <= SILENT_RECONNECT_SECONDS:
            return False
        if last_abort is not None and (now - last_abort).total_seconds() < MIN_ABORT_SPACING_SECONDS:
            return False
        silent = (now - last_frame).total_seconds()
        LOGGER.warning("Market feed silent for %.0fs while connected; aborting socket to reconnect", silent)
        self._abort_socket(now)
        return True

    def _abort_socket(self, now: datetime | None = None) -> None:
        with self._lock:
            app = self._socket
            self._last_abort_at = now or now_ist()
            self._aborts += 1
        inner = getattr(app, "sock", None)
        try:
            if inner is not None:
                inner.abort()                       # SHUT_RDWR: wakes blocked recv/send
        except Exception:
            LOGGER.debug("Feed socket abort raised")

    def wait_until_connected(self, timeout: float = 15.0) -> bool:
        return self._connected.wait(timeout)

    def stop(self, timeout: float = 5.0) -> bool:
        """Clean shutdown: stop reconnecting, then close the socket."""
        self._stop.set()
        self._connected.clear()
        with self._lock:
            socket = self._socket
        if socket is not None:
            # Raw abort wakes blocked I/O; WebSocket close-handshake may itself
            # block. The connection worker owns its normal cleanup.
            self._abort_socket()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._set_state(FeedState.DISCONNECTED)
        LOGGER.info("Market feed stopped")
        sends_drained = self._send_gate.acquire(blocking=False)
        if sends_drained:
            self._send_gate.release()
        return (thread is None or not thread.is_alive()) and sends_drained

    def close(self):
        return self.stop()

    # ----------------------------------------------------------- subscriptions

    def subscribe(self, instrument_keys: Iterable[str], mode: str | None = None) -> None:
        """Register instruments and push the subscription if already connected."""
        mode = mode or self.settings.feed.mode
        keys = [key for key in dict.fromkeys(instrument_keys) if key]
        if not keys:
            return
        with self._lock:
            new_keys = [key for key in keys if self._desired.get(key) != mode]
            for key in keys:
                self._desired[key] = mode
        if new_keys and self._connected.is_set():
            self._send_request("sub", new_keys, mode)

    def unsubscribe(self, instrument_keys: Iterable[str]) -> None:
        keys = [key for key in dict.fromkeys(instrument_keys) if key]
        removed: list[str] = []
        with self._lock:
            for key in keys:
                if self._desired.pop(key, None) is not None:
                    removed.append(key)
        if removed and self._connected.is_set():
            self._send_request("unsub", removed, self.settings.feed.mode)

    def subscriptions(self) -> dict[str, str]:
        with self._lock:
            return dict(self._desired)

    def _send_request(self, method: str, keys: list[str], mode: str) -> bool:
        """Send one binary request frame, batched to a safe size."""
        with self._lock:
            socket = self._socket
        if socket is None:
            return False
        try:
            from websocket import ABNF  # local import: optional at import time
        except ImportError:  # pragma: no cover - guarded at startup
            LOGGER.error("websocket-client is not installed; cannot manage subscriptions")
            return False

        for start in range(0, len(keys), _MAX_SUBSCRIPTION_BATCH):
            batch = keys[start:start + _MAX_SUBSCRIPTION_BATCH]
            message = {
                "guid": uuid.uuid4().hex,
                "method": method,
                "data": {"mode": mode, "instrumentKeys": batch},
            }
            payload = json.dumps(message).encode("utf-8")
            outcome = self._send_bounded(lambda: socket.send(payload, opcode=ABNF.OPCODE_BINARY),
                                         gate=self._send_gate)
            if outcome != "OK":
                LOGGER.warning("Subscription %s failed: %s", method, outcome)
                if outcome in ("TIMEOUT", "BUSY"):
                    self._abort_socket()             # half-open: reconnect replays subscriptions
                return False
            LOGGER.info("Feed %s mode=%s count=%d", method, mode, len(batch))
        return True

    @staticmethod
    def _send_bounded(action, timeout: float = SEND_TIMEOUT_SECONDS, gate=None) -> str:
        """Run a socket send on a helper thread; never block the caller past `timeout`."""
        result = {"outcome": "TIMEOUT"}
        if gate is not None and not gate.acquire(blocking=False):
            return "BUSY"

        def run():
            try:
                action()
                result["outcome"] = "OK"
            except Exception as error:
                result["outcome"] = type(error).__name__
            finally:
                if gate is not None:
                    gate.release()

        worker = threading.Thread(target=run, name="upstox-feed-send", daemon=True)
        try:
            worker.start()
        except Exception as error:
            if gate is not None:
                gate.release()
            return type(error).__name__
        worker.join(timeout)
        return result["outcome"]

    def _resubscribe_all(self) -> None:
        """Replay the desired set after a reconnect, grouped by mode."""
        with self._lock:
            desired = dict(self._desired)
        if not desired:
            return
        by_mode: dict[str, list[str]] = {}
        for key, mode in desired.items():
            by_mode.setdefault(mode, []).append(key)
        for mode, keys in by_mode.items():
            self._send_request("sub", keys, mode)

    # --------------------------------------------------------------- main loop

    def _run_forever(self) -> None:
        """Connect, serve, and reconnect with exponential backoff plus jitter."""
        backoff = _INITIAL_BACKOFF_SECONDS
        first = True
        while not self._stop.is_set():
            if not first:
                self._set_state(FeedState.RECONNECTING)
                # Full jitter avoids synchronised retries after an outage.
                delay = random.uniform(0.0, backoff)
                LOGGER.info("Reconnecting to market feed in %.1fs", delay)
                if self._stop.wait(delay):
                    break
                with self._lock:
                    self._reconnects += 1
            first = False

            try:
                self._connect_once()
                backoff = _INITIAL_BACKOFF_SECONDS
            except BrokerAuthError as error:
                # A dead token cannot be fixed by retrying quickly.
                self._set_state(FeedState.DISCONNECTED, str(error))
                LOGGER.error("Market feed authorisation failed: %s", error)
                backoff = self.settings.feed.max_reconnect_seconds
            except BrokerError as error:
                self._set_state(FeedState.DISCONNECTED, str(error))
                LOGGER.warning("Market feed error: %s", error)
                backoff = min(backoff * 2, self.settings.feed.max_reconnect_seconds)
            except Exception as error:  # never let the feed thread die
                self._set_state(FeedState.DISCONNECTED, type(error).__name__)
                LOGGER.exception("Unexpected market feed failure")
                backoff = min(backoff * 2, self.settings.feed.max_reconnect_seconds)

        self._set_state(FeedState.DISCONNECTED)

    def _connect_once(self) -> None:
        """One connection attempt, blocking until the socket closes."""
        try:
            import websocket
        except ImportError:
            raise BrokerError(
                "websocket-client is not installed. Run: pip install -r requirements.txt"
            ) from None

        # Fresh single-use URI per attempt. Logged only as a boolean success.
        feed_uri = self.client.feed_authorize()

        socket = websocket.WebSocketApp(
            feed_uri,
            on_open=self._handle_open,
            on_message=self._handle_message,
            on_error=self._handle_error,
            on_close=self._handle_close,
        )
        with self._lock:
            self._socket = socket

        try:
            # Our own ping detects a half-open TCP connection that would
            # otherwise silently deliver nothing until the staleness check fires.
            socket.run_forever(ping_interval=20, ping_timeout=10, reconnect=0)
        finally:
            self._connected.clear()
            with self._lock:
                self._socket = None
            if not self._stop.is_set():
                self._set_state(FeedState.DISCONNECTED)

    # --------------------------------------------------------------- callbacks

    def _handle_open(self, _socket: object) -> None:
        now = now_ist()
        with self._lock:
            self._connected_at = now
            self._last_frame_at = now
        self._connected.set()
        self._set_state(FeedState.CONNECTED)
        LOGGER.info("Market feed V3 connected")
        self._resubscribe_all()

    def _handle_message(self, _socket: object, message: bytes | str) -> None:
        received_at = now_ist()
        received_mono = time.monotonic()
        with self._lock:
            if self._last_receive_mono is not None:
                self._receive_gap_max = max(self._receive_gap_max, received_mono - self._last_receive_mono)
            self._last_receive_mono = received_mono
            self._last_frame_at = received_at

        if isinstance(message, str):
            # The V3 feed is binary. A text frame is an unexpected control or
            # error message; record it without attempting a protobuf decode.
            LOGGER.debug("Ignoring unexpected text frame from feed")
            return

        try:
            response = decode_feed_response(message)
        except ProtoDecodeError as error:
            with self._lock:
                self._decode_errors += 1
            LOGGER.warning("Feed frame could not be decoded: %s", error)
            return

        statuses = segment_statuses(response)
        if statuses:
            with self._lock:
                self._segment_status.update(statuses)
            if self._on_status is not None:
                self._safe(lambda: self._on_status(statuses))  # type: ignore[misc]

        if self._on_frame is not None:
            self._safe(lambda: self._on_frame(received_at, response))  # type: ignore[misc]

        ticks = ticks_from_response(response, received_at)
        if not ticks:
            return
        with self._lock:
            self._last_tick_at = received_at
            for tick in ticks:
                lag = (received_at - tick.timestamp).total_seconds()
                self._tick_lag_max = max(self._tick_lag_max, lag)
                self._future_ticks += int(lag < -5)
                prior = self._instrument_times.get(tick.instrument_key)
                self._out_of_order_ticks += int(prior is not None and tick.timestamp < prior)
                self._instrument_times[tick.instrument_key] = max(prior, tick.timestamp) if prior else tick.timestamp
            if len(self._instrument_times) > 1000:
                self._instrument_times = {k: v for k, v in self._instrument_times.items() if k in self._desired}
        if self._on_tick is not None:
            for tick in ticks:
                self._safe(lambda item=tick: self._on_tick(item))  # type: ignore[misc]

    def _handle_error(self, _socket: object, error: object) -> None:
        # `error` can contain the connection URL, which embeds the auth code.
        # Only the exception type is recorded.
        name = type(error).__name__ if isinstance(error, BaseException) else "FeedError"
        with self._lock:
            self._socket_errors[name] = self._socket_errors.get(name, 0) + 1
        self._set_state(FeedState.DISCONNECTED, name)
        LOGGER.warning("Market feed socket error: %s", name)

    def _handle_close(self, _socket: object, status: object, _message: object) -> None:
        self._connected.clear()
        if not self._stop.is_set():
            self._set_state(FeedState.DISCONNECTED)
        LOGGER.info("Market feed closed (status=%s)", status)

    def _safe(self, action: Callable[[], None]) -> None:
        """A consumer exception must never kill the feed thread."""
        started = time.monotonic()
        try:
            action()
        except Exception:
            LOGGER.exception("Feed consumer raised; continuing")
        finally:
            elapsed = time.monotonic() - started
            with self._lock:
                self._callback_max_seconds = max(self._callback_max_seconds, elapsed)
                self._callback_slow_count += int(elapsed > .05)

    # ------------------------------------------------------------ diagnostics

    def health(self) -> dict[str, object]:
        with self._lock:
            return {
                "state": str(self.state),
                "connected_at": self._connected_at,
                "last_tick_at": self._last_tick_at,
                "last_frame_at": self._last_frame_at,
                "reconnects": self._reconnects,
                "decode_errors": self._decode_errors,
                "subscribed": len(self._desired),
                "last_error": self._last_error,
                "silent_aborts": self._aborts,
                "callback_max_seconds": self._callback_max_seconds,
                "callback_slow_count": self._callback_slow_count,
                "receive_gap_max_seconds": self._receive_gap_max,
                "tick_lag_max_seconds": self._tick_lag_max,
                "future_tick_count": self._future_ticks,
                "out_of_order_tick_count": self._out_of_order_ticks,
                "socket_errors_by_type": dict(self._socket_errors),
            }


class NullFeed:
    """Stand-in used by replay and dry-run so callers need no special cases."""

    state = FeedState.DISCONNECTED
    last_tick_at: datetime | None = None
    reconnect_count = 0
    last_error = ""

    def start(self, subscriptions: dict[str, str] | None = None) -> None:
        return None

    def wait_until_connected(self, timeout: float = 0.0) -> bool:
        return False

    def stop(self, timeout: float = 0.0) -> None:
        return None

    def subscribe(self, instrument_keys: Iterable[str], mode: str | None = None) -> None:
        return None

    def unsubscribe(self, instrument_keys: Iterable[str]) -> None:
        return None

    def subscriptions(self) -> dict[str, str]:
        return {}

    def is_connected(self) -> bool:
        return False

    @property
    def segment_status(self) -> dict[str, str]:
        return {}

    def health(self) -> dict[str, object]:
        return {"state": str(self.state), "subscribed": 0}
