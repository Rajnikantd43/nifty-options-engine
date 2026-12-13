"""Alert delivery, channel fan-out and duplicate-signal protection.

The duplicate guard is the reason this class exists. Without it the system would
re-send the same CALL alert every five minutes for as long as the setup persists,
which is the fastest way to make a real alert unreadable.

The guard has three parts:

1. A **signal state machine** (FLAT / CALL_WATCH / PUT_WATCH / CALL_ACTIVE /
   PUT_ACTIVE / COOLDOWN). While a position is ACTIVE, entry alerts are
   suppressed entirely — the job then is monitoring, not hunting.
2. A **materiality test** (`signal_engine.material_change`): an unchanged setup
   is not re-alerted; a direction change, confidence change or meaningful score
   move is.
3. A **minimum re-alert interval**, so even a genuinely changing setup cannot
   produce a burst.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import threading

from app.alerts import formatter
from app.alerts.base import DeliveryResult, Notifier
from app.alerts.console import ConsoleNotifier
from app.analysis import signal_engine
from app.config.settings import Settings
from app.market_data.models import (
    AIDecision, Candidate, ContractChoice, Direction, EntryPlan, ExitReason,
    MarketSnapshot, PaperPosition, SignalDecision, SignalState,
)
from app.utils.logging import get_logger
from app.utils.time_utils import require_aware

LOGGER = get_logger("alert-manager")

MIN_REALERT_MINUTES = 15


@dataclass
class AlertState:
    """What has already been sent. Rebuilt from CSV on restart."""

    signal_state: SignalState = SignalState.FLAT
    last_signal: SignalDecision | None = None
    last_entry_alert_at: datetime | None = None
    last_entry_direction: Direction | None = None
    last_entry_strike: float | None = None
    last_exit_alert_at: datetime | None = None
    cooldown_until: datetime | None = None
    entry_alerts_sent: int = 0
    exit_alerts_sent: int = 0
    suppressed: int = 0
    reasons: list[str] = field(default_factory=list)


def build_notifiers(settings: Settings) -> list[Notifier]:
    """Construct the configured channels. Console is always present.

    Console is unconditional so there is always one channel that cannot fail,
    which means a Telegram outage degrades observability rather than removing it.
    """
    notifiers: list[Notifier] = [ConsoleNotifier()]
    channels = settings.alerts.channels

    if "telegram" in channels:
        from app.alerts.telegram import TelegramNotifier
        notifiers.append(TelegramNotifier(settings.alerts))
    if "email" in channels:
        from app.alerts.email import EmailNotifier
        notifiers.append(EmailNotifier(settings.alerts))
    return notifiers


class AlertManager:
    """Decides whether to alert, renders it, and fans it out to every channel."""

    def __init__(self, settings: Settings, notifiers: list[Notifier] | None = None,
                 state: AlertState | None = None) -> None:
        self.settings = settings
        self.notifiers = notifiers if notifiers is not None else build_notifiers(settings)
        self.state = state if state is not None else AlertState()
        self.deliveries: list[DeliveryResult] = []
        self._dispatch_local = threading.local()

    @property
    def last_deliveries(self):
        """Only the last dispatch on this thread, not another agent's deliveries."""
        return list(getattr(self._dispatch_local, 'results', ()))

    # ----------------------------------------------------------------- health

    def channel_status(self) -> list[tuple[str, str]]:
        result = []
        for notifier in self.notifiers:
            if not notifier.configured():
                result.append((notifier.name, "NOT CONFIGURED"))
            elif hasattr(notifier, "healthy") and not notifier.healthy():
                result.append((notifier.name, "DEGRADED"))
            else:
                result.append((notifier.name, "OK"))
        return result

    def healthy(self) -> bool:
        """At least one configured channel is working."""
        if self.settings.alerts.require_remote:
            remote = [n for n in self.notifiers if n.name != "console"]
            return bool(remote) and all(
                n.configured() and not getattr(n, "last_error", "")
                and (not hasattr(n, "healthy") or n.healthy()) for n in remote)
        return any(notifier.configured()
                   and (not hasattr(notifier, "healthy") or notifier.healthy())
                   for notifier in self.notifiers)

    # ------------------------------------------------------------- dispatching

    def _dispatch(self, subject: str, body: str) -> bool:
        """Send to every channel. Returns True if any channel accepted it."""
        delivered = False
        self._dispatch_local.results = []
        for notifier in self.notifiers:
            if not notifier.configured():
                continue
            try:
                result = notifier.send(subject, body)
            except Exception as error:
                # BaseNotifier already contains exceptions; this is the last
                # line of defence for a custom notifier that does not.
                LOGGER.warning("Notifier %s raised %s; continuing", notifier.name, type(error).__name__)
                result = DeliveryResult(notifier.name, False, 1, type(error).__name__)
            self.deliveries.append(result)
            self._dispatch_local.results.append(result)
            delivered = delivered or result.delivered
        if self.settings.alerts.require_remote:
            return delivered and self.healthy()
        return delivered

    # -------------------------------------------------------- duplicate guard

    def should_send_entry(self, now: datetime, signal: SignalDecision,
                          contract: ContractChoice) -> tuple[bool, str]:
        """Whether this entry setup warrants a fresh alert."""
        now = require_aware(now)
        state = self.state

        if state.signal_state in (SignalState.CALL_ACTIVE, SignalState.PUT_ACTIVE):
            return False, "a paper position is already active; monitoring instead"

        if state.cooldown_until is not None and now < state.cooldown_until:
            return False, f"in alert cooldown until {state.cooldown_until:%H:%M}"

        direction = signal.direction
        same_setup = (state.last_entry_direction is direction
                      and state.last_entry_strike is not None
                      and abs(state.last_entry_strike - contract.strike) < 1e-6)

        if same_setup and state.last_entry_alert_at is not None:
            elapsed = now - state.last_entry_alert_at
            if elapsed < timedelta(minutes=MIN_REALERT_MINUTES):
                return False, (f"the same {direction} setup was alerted "
                               f"{elapsed.seconds // 60} minutes ago")
            if not signal_engine.material_change(state.last_signal, signal, self.settings):
                return False, "no material change since the last alert"

        return True, "new setup"

    # -------------------------------------------------------------- entry path

    def send_entry(
        self,
        snapshot: MarketSnapshot,
        signal: SignalDecision,
        contract: ContractChoice,
        plan: EntryPlan,
        ai: AIDecision | None = None,
        lots: int = 0,
        quantity: int = 0,
        force: bool = False,
    ) -> tuple[bool, str]:
        """Render and send an entry alert if the duplicate guard allows it."""
        if signal.candidate is Candidate.NO_TRADE:
            return False, "no candidate"

        if not force:
            allowed, reason = self.should_send_entry(snapshot.timestamp, signal, contract)
            if not allowed:
                self.state.suppressed += 1
                self.state.reasons.append(reason)
                LOGGER.info("Entry alert suppressed: %s", reason)
                return False, reason

        supporting, conflicting = signal_engine.supporting_and_conflicting(signal)
        body = formatter.entry_alert(
            snapshot=snapshot, signal=signal, contract=contract, plan=plan,
            supporting=supporting, conflicting=conflicting, ai=ai,
            lots=lots, quantity=quantity,
        )
        subject = formatter.subject_for_entry(signal, snapshot, contract)
        if self.settings.alerts.engine_under_review:
            subject, body = formatter.under_review(subject, body)
        delivered = self._dispatch(subject, body)

        if not delivered:
            return False, "no channel accepted the alert"
        state = self.state
        state.last_signal = signal
        state.last_entry_alert_at = require_aware(snapshot.timestamp)
        state.last_entry_direction = signal.direction
        state.last_entry_strike = contract.strike
        state.entry_alerts_sent += 1
        state.signal_state = (SignalState.CALL_ACTIVE
                              if signal.direction is Direction.CALL
                              else SignalState.PUT_ACTIVE)
        return delivered, "sent" if delivered else "no channel accepted the alert"

    # --------------------------------------------------------------- exit path

    def send_exit(
        self,
        position: PaperPosition,
        snapshot: MarketSnapshot,
        reason: ExitReason,
        evidence: tuple[str, ...],
        current_premium: float | None,
        partial: bool = False,
    ) -> bool:
        """Send an exit alert. Never suppressed: an exit is always material."""
        body = formatter.exit_alert(
            position=position, snapshot=snapshot, reason=reason, evidence=evidence,
            current_premium=current_premium, partial=partial,
        )
        subject = formatter.subject_for_exit(position, reason, snapshot)
        delivered = self._dispatch(subject, body)

        state = self.state
        state.last_exit_alert_at = require_aware(snapshot.timestamp)
        state.exit_alerts_sent += 1
        if not partial:
            state.signal_state = SignalState.COOLDOWN
            cooldown = self.settings.risk.cooldown_after_loss_minutes
            state.cooldown_until = (require_aware(snapshot.timestamp)
                                    + timedelta(minutes=max(cooldown, 5)))
            state.last_signal = None
            state.last_entry_direction = None
            state.last_entry_strike = None
        return delivered

    # ------------------------------------------------------------ state moves

    def mark_watch(self, candidate: Candidate) -> None:
        """Record a candidate that did not clear risk, for observability."""
        if self.state.signal_state in (SignalState.CALL_ACTIVE, SignalState.PUT_ACTIVE):
            return
        if candidate is Candidate.CALL_CANDIDATE:
            self.state.signal_state = SignalState.CALL_WATCH
        elif candidate is Candidate.PUT_CANDIDATE:
            self.state.signal_state = SignalState.PUT_WATCH

    def release_cooldown(self, now: datetime) -> None:
        state = self.state
        if (state.signal_state is SignalState.COOLDOWN
                and state.cooldown_until is not None
                and require_aware(now) >= state.cooldown_until):
            state.signal_state = SignalState.FLAT
            state.cooldown_until = None

    def go_flat(self) -> None:
        self.state.signal_state = SignalState.FLAT

    def notify(self, subject: str, body: str) -> bool:
        """Send an operational message (startup, shutdown, daily summary)."""
        return self._dispatch(subject, body)

    def close(self) -> None:
        for notifier in self.notifiers:
            closer = getattr(notifier, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    LOGGER.debug("Notifier %s close raised", notifier.name)
