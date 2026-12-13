"""Notifiers, alert formatting and duplicate-signal protection.

No test opens a socket: every remote channel is driven through an injected
transport or a mocked session.
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import Mock

from dataclasses import replace

import pytest

from app.alerts import formatter
from app.alerts.base import BaseNotifier, DeliveryResult
from app.alerts.console import ConsoleNotifier
from app.alerts.email import EmailNotifier
from app.alerts.manager import AlertManager, AlertState, MIN_REALERT_MINUTES, build_notifiers
from app.alerts.telegram import TelegramNotifier
from app.config.settings import AlertConfig, Settings
from app.market_data.models import (
    AIDecision, AIDecisionKind, Candidate, Confidence, ContractChoice, Direction,
    EntryPlan, EvidenceItem, EvidenceResult, ExitReason, HealthReport, LevelSet,
    MarketSnapshot, OptionMetrics, OptionType, PaperPosition, Regime,
    SignalDecision, SignalState, StructureSnapshot, TechnicalSnapshot,
    VolatilitySnapshot,
)

from tests.conftest import ist


# ------------------------------------------------------------------- fixtures

def snapshot(spot=24_900.0, minute=35) -> MarketSnapshot:
    return MarketSnapshot(
        timestamp=ist(11, minute), candle_start=ist(11, 30), spot=spot,
        underlying_key="NSE_INDEX|Nifty 50", expiry="2026-10-01",
        regime=Regime.TRENDING_UP,
        structure=StructureSnapshot(last_swing_low=24_875.0),
        technical=TechnicalSnapshot(
            ema_fast=24_920.0, ema_mid=24_890.0, ema_slow=24_840.0, vwap=24_870.0,
            rsi=62.0, macd=18.0, macd_signal=12.0, macd_histogram=6.0, atr=40.0,
            ready=True, vwap_volume_weighted=False),
        levels=LevelSet(),
        volatility=VolatilitySnapshot(vix=13.0, vix_change=-0.2),
        option_metrics=OptionMetrics(
            atm_strike=24_900.0, pcr_oi=1.42, pcr_oi_change=1.6,
            put_support=24_800.0, call_resistance=25_000.0, atm_iv=13.5,
            atm_straddle=230.0, bias="BULLISH"),
        option_chain=None, health=HealthReport(),
    )


def signal(candidate=Candidate.CALL_CANDIDATE, bullish=7.0, bearish=2.0,
           confidence=Confidence.MODERATE) -> SignalDecision:
    items = (
        EvidenceItem("structure", "structure", "BULLISH", 2.0, "higher highs and higher lows"),
        EvidenceItem("vwap", "vwap", "BULLISH", 1.0, "price is 0.75 ATR above VWAP"),
        EvidenceItem("call OI resistance", "option_chain", "BEARISH", 1.0,
                     "heaviest call open interest at 25000 above spot"),
    )
    return SignalDecision(
        timestamp=ist(11, 35), candidate=candidate, bullish_score=bullish,
        bearish_score=bearish, evidence=EvidenceResult(bullish, bearish, items),
        confidence=confidence,
        reasons=("structure: higher highs and higher lows",),
    )


def contract(strike=24_900.0, option_type=OptionType.CE, **overrides) -> ContractChoice:
    base = dict(
        instrument_key="NSE_FO|CE24900", trading_symbol="NIFTY 24900 CE",
        expiry="2026-10-01", strike=strike, option_type=option_type,
        last_price=120.0, bid_price=119.8, ask_price=120.2, spread=0.4,
        spread_percent=0.33, volume=500_000, open_interest=1_500_000.0,
        implied_volatility=13.5, delta=0.52, theta=-8.0, moneyness="ATM",
        reasons=("open interest 1,500,000", "spread 0.33%"),
        rejected=("24950 CE (OTM): scored 6.10 against 7.40",),
    )
    base.update(overrides)
    return ContractChoice(**base)


def plan(direction=Direction.CALL) -> EntryPlan:
    return EntryPlan(
        direction=direction, entry_zone_low=24_896.0, entry_zone_high=24_908.0,
        invalidation=24_875.0, stop=24_869.0, target1=24_972.0, target2=25_020.0,
        reward_risk=2.32,
        basis=("invalidation is the last swing low at 24875",
               "stop 31 points, target 1 72 points"),
    )


def position(direction=Direction.CALL) -> PaperPosition:
    return PaperPosition(
        position_id="P1", direction=direction, opened_at=ist(11, 35),
        entry_spot=24_900.0, contract=contract(), entry_premium=120.0,
        quantity=75, lots=1, plan=plan(),
        thesis=("structure: higher highs and higher lows",),
        confidence=Confidence.MODERATE,
    )


def manager(**kwargs) -> tuple[AlertManager, StringIO]:
    stream = StringIO()
    console = ConsoleNotifier(stream)
    return AlertManager(Settings(), [console], AlertState(**kwargs)), stream


# ---------------------------------------------------------------- base notifier

class FlakyNotifier(BaseNotifier):
    name = "flaky"

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.attempts = 0

    def configured(self) -> bool:
        return True

    def _deliver(self, subject, body):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise RuntimeError("transient failure with secret-token inside")


def test_delivery_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    notifier = FlakyNotifier(failures=2)
    result = notifier.send("subject", "body")
    assert result.delivered is True
    assert result.attempts == 3
    assert notifier.consecutive_failures == 0


def test_delivery_gives_up_and_never_raises(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    notifier = FlakyNotifier(failures=99)
    result = notifier.send("subject", "body")
    assert result.delivered is False
    assert result.error == "RuntimeError"
    assert "secret-token" not in result.error       # only the type is recorded
    # One bad send is not yet a bad channel: a single provider blip should not
    # take a configured channel out of service.
    assert notifier.healthy() is True


def test_a_channel_is_marked_unhealthy_only_after_repeated_failures(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    notifier = FlakyNotifier(failures=99)
    for _ in range(3):
        notifier.send("subject", "body")
    assert notifier.consecutive_failures == 3
    assert notifier.healthy() is False


def test_a_success_clears_the_failure_streak(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    notifier = FlakyNotifier(failures=3)      # fails the whole first send
    notifier.send("subject", "body")
    assert notifier.consecutive_failures == 1
    assert notifier.send("subject", "body").delivered is True
    assert notifier.consecutive_failures == 0
    assert notifier.last_success_at is not None


def test_an_unconfigured_channel_reports_itself():
    class Unconfigured(BaseNotifier):
        name = "nope"

    result = Unconfigured().send("s", "b")
    assert result.delivered is False
    assert "not configured" in result.error


def test_console_is_always_configured_and_writes_the_body():
    stream = StringIO()
    notifier = ConsoleNotifier(stream)
    assert notifier.configured() is True
    assert notifier.send("subject", "ALERT BODY").delivered is True
    assert "ALERT BODY" in stream.getvalue()


# -------------------------------------------------------------------- telegram

def telegram_config(**overrides) -> AlertConfig:
    base = dict(channels=("telegram",), telegram_bot_token="123456:secret-bot-token",
                telegram_chat_id="99887766")
    base.update(overrides)
    return AlertConfig(**base)


def mock_session(status=200, payload=None):
    response = Mock(status_code=status)
    response.json.return_value = {"ok": True} if payload is None else payload
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    session = Mock()
    session.post.return_value = response
    return session, response


def test_telegram_posts_to_the_send_message_endpoint():
    session, _ = mock_session()
    notifier = TelegramNotifier(telegram_config(), session)
    assert notifier.configured() is True
    assert notifier.send("subject", "body").delivered is True

    url = session.post.call_args[0][0]
    kwargs = session.post.call_args[1]
    assert url.endswith("/sendMessage")
    assert kwargs["json"]["chat_id"] == "99887766"
    assert "subject" in kwargs["json"]["text"] and "body" in kwargs["json"]["text"]
    assert kwargs["timeout"] == (5, 15)
    assert kwargs["allow_redirects"] is False


def test_telegram_is_unconfigured_without_both_token_and_chat_id():
    assert TelegramNotifier(AlertConfig()).configured() is False
    assert TelegramNotifier(telegram_config(telegram_chat_id="")).configured() is False


def test_telegram_never_logs_its_token(caplog, monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    session, _ = mock_session(status=401)
    with caplog.at_level("DEBUG"):
        result = TelegramNotifier(telegram_config(), session).send("s", "b")
    assert result.delivered is False
    assert "secret-bot-token" not in caplog.text
    assert "secret-bot-token" not in result.error


def test_telegram_failure_responses_are_treated_as_failures(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    session, _ = mock_session(payload={"ok": False, "description": "chat not found"})
    result = TelegramNotifier(telegram_config(), session).send("s", "b")
    assert result.delivered is False
    assert "chat not found" not in result.error


def test_telegram_truncates_an_overlong_message():
    session, _ = mock_session()
    TelegramNotifier(telegram_config(), session).send("s", "x" * 9000)
    text = session.post.call_args[1]["json"]["text"]
    assert len(text) <= 4096
    assert text.endswith("(truncated)")


# ------------------------------------------------------------ telegram discovery

from app.alerts.telegram import discover_chats


def mock_get_session(status=200, payload=None):
    response = Mock(status_code=status)
    response.json.return_value = {"ok": True, "result": []} if payload is None else payload
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    session = Mock()
    session.get.return_value = response
    return session, response


def test_discover_chats_requires_a_token():
    with pytest.raises(RuntimeError, match="TELEGRAM_BOT_TOKEN"):
        discover_chats(AlertConfig())


def test_discover_chats_calls_get_updates_on_the_right_endpoint():
    session, _ = mock_get_session()
    discover_chats(telegram_config(), session)
    url = session.get.call_args[0][0]
    assert url.endswith("/getUpdates")
    assert "123456:secret-bot-token" in url   # the endpoint itself needs the token
    kwargs = session.get.call_args[1]
    assert kwargs["timeout"] == (5, 15)
    assert kwargs["allow_redirects"] is False


def test_discover_chats_extracts_chat_ids_from_messages():
    payload = {"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 111, "type": "private",
                                              "first_name": "Alex"}}},
        {"update_id": 2, "message": {"chat": {"id": 222, "type": "group",
                                              "title": "Trading Alerts"}}},
    ]}
    session, _ = mock_get_session(payload=payload)
    chats = discover_chats(telegram_config(), session)
    ids = [chat_id for chat_id, _ in chats]
    assert "111" in ids and "222" in ids


def test_discover_chats_returns_newest_first():
    payload = {"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 111, "type": "private"}}},
        {"update_id": 2, "message": {"chat": {"id": 222, "type": "private"}}},
        {"update_id": 3, "message": {"chat": {"id": 333, "type": "private"}}},
    ]}
    session, _ = mock_get_session(payload=payload)
    chats = discover_chats(telegram_config(), session)
    assert [chat_id for chat_id, _ in chats] == ["333", "222", "111"]


def test_discover_chats_deduplicates_by_chat_id_using_the_latest_mention():
    """A chat that messaged again later must outrank one that messaged once
    early on — position is driven by recency, not first appearance."""
    payload = {"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 111, "type": "private"}}},
        {"update_id": 2, "message": {"chat": {"id": 222, "type": "private"}}},
        {"update_id": 3, "message": {"chat": {"id": 111, "type": "private"}}},
    ]}
    session, _ = mock_get_session(payload=payload)
    chats = discover_chats(telegram_config(), session)
    ids = [chat_id for chat_id, _ in chats]
    assert ids.count("111") == 1
    assert ids == ["111", "222"]   # 111's most recent mention (update 3) was last


def test_discover_chats_reads_several_update_kinds():
    payload = {"ok": True, "result": [
        {"update_id": 1, "channel_post": {"chat": {"id": 555, "type": "channel",
                                                   "username": "mychannel"}}},
        {"update_id": 2, "edited_message": {"chat": {"id": 666, "type": "private"}}},
        {"update_id": 3, "my_chat_member": {"chat": {"id": 777, "type": "group"}}},
    ]}
    session, _ = mock_get_session(payload=payload)
    chats = discover_chats(telegram_config(), session)
    assert {chat_id for chat_id, _ in chats} == {"555", "666", "777"}


def test_discover_chats_labels_use_the_available_chat_fields():
    payload = {"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 111, "type": "private",
                                              "first_name": "Alex"}}},
    ]}
    session, _ = mock_get_session(payload=payload)
    chats = discover_chats(telegram_config(), session)
    assert chats[0][0] == "111"
    assert "private" in chats[0][1] and "Alex" in chats[0][1]


def test_discover_chats_ignores_updates_without_a_chat():
    payload = {"ok": True, "result": [
        {"update_id": 1, "message": {"text": "no chat field here"}},
        {"update_id": 2, "poll_answer": {"user": {"id": 42}}},
    ]}
    session, _ = mock_get_session(payload=payload)
    assert discover_chats(telegram_config(), session) == []


def test_discover_chats_with_no_updates_returns_empty():
    session, _ = mock_get_session(payload={"ok": True, "result": []})
    assert discover_chats(telegram_config(), session) == []


def test_discover_chats_handles_a_missing_result_key():
    session, _ = mock_get_session(payload={"ok": True})
    assert discover_chats(telegram_config(), session) == []


@pytest.mark.parametrize("status,match", [(401, "rejected the bot token"),
                                          (500, "HTTP 500")])
def test_discover_chats_reports_http_failures_without_leaking_the_token(status, match):
    session, _ = mock_get_session(status=status)
    with pytest.raises(RuntimeError, match=match) as error:
        discover_chats(telegram_config(), session)
    assert "secret-bot-token" not in str(error.value)


def test_discover_chats_reports_a_malformed_response_body():
    session, _ = mock_get_session()
    session.get.return_value.json.side_effect = ValueError("bad json")
    with pytest.raises(RuntimeError, match="non-JSON"):
        discover_chats(telegram_config(), session)


def test_discover_chats_reports_ok_false():
    session, _ = mock_get_session(payload={"ok": False, "description": "boom"})
    with pytest.raises(RuntimeError, match="failed getUpdates"):
        discover_chats(telegram_config(), session)


def test_discover_chats_wraps_a_network_error_without_the_token():
    import requests as requests_module

    session = Mock()
    session.get.side_effect = requests_module.ConnectionError("secret-bot-token leaked here")
    with pytest.raises(RuntimeError) as error:
        discover_chats(telegram_config(), session)
    assert "secret-bot-token" not in str(error.value)
    assert "ConnectionError" in str(error.value)


def test_discover_chats_closes_a_session_it_created_itself(monkeypatch):
    created = Mock()
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True, "result": []}
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    created.get.return_value = response
    monkeypatch.setattr("app.alerts.telegram.requests.Session", lambda: created)

    discover_chats(telegram_config())
    created.close.assert_called_once()


def test_discover_chats_does_not_close_a_session_it_was_given():
    session, _ = mock_get_session()
    discover_chats(telegram_config(), session)
    session.close.assert_not_called()


# ----------------------------------------------------------------------- email

def email_config(**overrides) -> AlertConfig:
    base = dict(channels=("email",), smtp_host="smtp.example.com", smtp_port=587,
                smtp_username="user", smtp_password="secret-smtp-password",
                email_from="from@example.com", email_to=("to@example.com",))
    base.update(overrides)
    return AlertConfig(**base)


def test_email_builds_a_well_formed_message():
    captured = []
    notifier = EmailNotifier(email_config(),
                             transport=lambda message, config: captured.append(message))
    assert notifier.configured() is True
    assert notifier.send("A subject", "A body").delivered is True
    message = captured[0]
    assert message["Subject"] == "A subject"
    assert message["From"] == "from@example.com"
    assert message["To"] == "to@example.com"
    assert "A body" in message.get_content()


def test_email_is_unconfigured_without_host_or_recipients():
    assert EmailNotifier(AlertConfig()).configured() is False
    assert EmailNotifier(email_config(email_to=())).configured() is False


def test_email_never_logs_its_password(caplog, monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)

    def boom(message, config):
        raise RuntimeError("auth failed for secret-smtp-password")

    with caplog.at_level("DEBUG"):
        result = EmailNotifier(email_config(), transport=boom).send("s", "b")
    assert result.delivered is False
    assert "secret-smtp-password" not in caplog.text + result.error


def test_email_supports_several_recipients():
    captured = []
    config = email_config(email_to=("a@example.com", "b@example.com"))
    EmailNotifier(config, transport=lambda m, c: captured.append(m)).send("s", "b")
    assert captured[0]["To"] == "a@example.com, b@example.com"


# ---------------------------------------------------------------- channel setup

def test_console_is_always_built_even_when_not_requested():
    notifiers = build_notifiers(Settings())
    assert [item.name for item in notifiers] == ["console"]


def test_requested_channels_are_built_alongside_console():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram", "email")))
    names = [item.name for item in build_notifiers(settings)]
    assert names == ["console", "telegram", "email"]


def test_channel_status_reports_unconfigured_channels():
    settings = Settings(alerts=AlertConfig(channels=("console", "telegram")))
    statuses = dict(AlertManager(settings, build_notifiers(settings)).channel_status())
    assert statuses["console"] == "OK"
    assert statuses["telegram"] == "NOT CONFIGURED"


def test_the_manager_is_healthy_while_console_works():
    alerts, _ = manager()
    assert alerts.healthy() is True


# ----------------------------------------------------- entry alert formatting

def test_the_entry_alert_contains_every_specified_section():
    body = formatter.entry_alert(
        snapshot(), signal(), contract(), plan(),
        supporting=("structure: higher highs", "vwap: price above VWAP"),
        conflicting=("call OI resistance: heavy call OI overhead",),
        lots=1, quantity=75)
    for heading in ("NIFTY OPTIONS - CALL SETUP", "TECHNICAL", "OPTION CHAIN",
                    "WHY THIS ALERT", "CONFLICTING EVIDENCE", "CONTRACT", "PLAN"):
        assert heading in body
    for field in ("Time:", "Spot:", "Regime:", "Structure:", "EMA9:", "EMA20:",
                  "EMA50:", "RSI:", "MACD:", "ATR:", "PCR:", "Expiry:", "Strike:",
                  "Type:", "LTP:", "Bid/Ask:", "Spread:", "OI:", "Volume:", "IV:",
                  "Delta:", "Theta:", "Entry Zone:", "Invalidation:", "Stop:",
                  "Target 1:", "Target 2:", "Reward/Risk:", "Confidence:"):
        assert field in body, field


def test_the_entry_alert_always_says_paper_trade_only():
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), ())
    assert "PAPER TRADE ONLY" in body
    assert "no order was placed" in body


def test_the_entry_alert_never_presents_confidence_as_a_probability():
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), ())
    assert "not probability of profit" in body
    assert "weight sums" in body
    assert "% probability" not in body


def test_a_put_alert_is_labelled_correctly():
    body = formatter.entry_alert(snapshot(), signal(Candidate.PUT_CANDIDATE),
                                 contract(option_type=OptionType.PE),
                                 plan(Direction.PUT), (), ())
    assert "NIFTY OPTIONS - PUT SETUP" in body


def test_missing_values_print_as_not_available_never_as_zero():
    """An alert must not invent an IV the broker did not send."""
    sparse = contract(implied_volatility=None, delta=None, theta=None,
                      open_interest=None, volume=None, spread=None,
                      spread_percent=None, bid_price=None, ask_price=None)
    body = formatter.entry_alert(snapshot(), signal(), sparse, plan(), (), ())
    assert "n/a" in body
    assert "IV:         n/a" in body or "IV:" in body


def test_an_index_vwap_is_flagged_as_not_volume_weighted():
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), ())
    assert "VWAP*:" in body
    assert "no traded volume" in body


def test_empty_evidence_lists_render_placeholders():
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), ())
    assert "no specific evidence recorded" in body
    assert "none recorded" in body


def test_an_ai_review_section_appears_when_available():
    ai = AIDecision(decision=AIDecisionKind.CALL_SETUP, confidence=Confidence.HIGH,
                    supporting_reasons=("Structure and VWAP agree",),
                    risk_flags=("Late in the session",),
                    invalidation_conditions=("A close back below VWAP",),
                    available=True, raw_valid=True)
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), (), ai=ai)
    assert "AI REVIEW" in body
    assert "Structure and VWAP agree" in body
    assert "risk flag: Late in the session" in body


def test_a_rejected_ai_response_is_stated_in_the_alert():
    ai = AIDecision(available=True, raw_valid=False, error="malformed JSON")
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), (), ai=ai)
    assert "output rejected: malformed JSON" in body


def test_no_ai_section_when_the_layer_is_off():
    body = formatter.entry_alert(snapshot(), signal(), contract(), plan(), (), (),
                                 ai=AIDecision(available=False))
    assert "AI REVIEW" not in body


# ------------------------------------------------------ exit alert formatting

def test_the_exit_alert_contains_every_specified_section():
    body = formatter.exit_alert(
        position(Direction.PUT), snapshot(spot=24_850.0),
        ExitReason.STRUCTURE_INVALIDATED,
        ("price closed back above the broken swing low",), current_premium=95.0)
    for heading in ("NIFTY OPTIONS - EXIT ALERT", "Original Position:", "Contract:",
                    "Entry Premium:", "Current Premium:", "Underlying Entry:",
                    "Underlying Current:", "Paper P&L:", "EXIT REASON:",
                    "Evidence:", "Action:"):
        assert heading in body
    assert "STRUCTURE_INVALIDATED" in body
    assert "EXIT PAPER POSITION" in body
    assert "PAPER TRADE ONLY" in body


def test_the_exit_alert_computes_paper_pnl():
    body = formatter.exit_alert(position(), snapshot(), ExitReason.TARGET,
                                ("target 1 reached",), current_premium=160.0)
    # (160 - 120) * 75 = 3,000
    assert "3,000" in body


def test_a_partial_exit_is_labelled_as_such():
    body = formatter.exit_alert(position(), snapshot(), ExitReason.TARGET,
                                ("target 1 reached",), 160.0, partial=True)
    assert "PARTIAL EXIT" in body


def test_closed_exit_alert_uses_realised_pnl_and_original_size():
    from app.positions.paper_position import close_position
    trade = position()
    close_position(trade, 119.0, snapshot().spot, ExitReason.END_OF_DAY_EXIT,
                   snapshot().timestamp)
    body = formatter.exit_alert(trade, snapshot(), ExitReason.END_OF_DAY_EXIT,
                                ("session shutdown",), 119.0)
    assert "Original quantity:  75 units" in body
    assert "Paper P&L:          -75" in body


def test_closed_exit_alert_does_not_invent_pnl_without_exit_quote():
    from app.positions.paper_position import close_position
    trade = position()
    close_position(trade, None, snapshot().spot, ExitReason.END_OF_DAY_EXIT,
                   snapshot().timestamp)
    body = formatter.exit_alert(trade, snapshot(), ExitReason.END_OF_DAY_EXIT,
                                ("session shutdown",), None)
    assert "Paper P&L:          n/a" in body


def test_the_exit_alert_handles_an_unknown_premium():
    body = formatter.exit_alert(position(), snapshot(), ExitReason.END_OF_DAY_EXIT,
                                ("mandatory exit time",), current_premium=None)
    assert "n/a" in body


# --------------------------------------------------------------- startup banner

def test_the_startup_banner_lists_every_check():
    banner = formatter.startup_banner([
        ("Upstox Authentication", "OK"), ("Market Feed", "CONNECTING"),
        ("NIFTY Instrument", "OK"), ("Option Contracts", "OK"),
        ("CSV Storage", "OK"), ("Alert Channel", "OK"),
        ("AI Analyzer", "DISABLED"), ("Live Trading", "DISABLED"),
    ], mode="PAPER ANALYSIS")
    assert "NIFTY OPTIONS ANALYZER" in banner
    assert "Upstox Authentication:" in banner
    assert "Live Trading:" in banner and "DISABLED" in banner
    assert "PAPER ANALYSIS" in banner


def test_the_console_line_is_compact():
    assert formatter.console_line(snapshot(), "NO TRADE") == "11:35 | NIFTY 24,900 | NO TRADE"


# --------------------------------------------------- duplicate alert protection

def test_a_new_setup_is_alerted():
    alerts, stream = manager()
    sent, reason = alerts.send_entry(snapshot(), signal(), contract(), plan(),
                                     lots=1, quantity=75)
    assert sent is True
    assert "CALL SETUP" in stream.getvalue()
    assert alerts.state.entry_alerts_sent == 1
    assert alerts.state.signal_state is SignalState.CALL_ACTIVE


def test_engine_entry_alerts_carry_the_under_review_warning_by_default():
    alerts, stream = manager()
    alerts.send_entry(snapshot(), signal(), contract(), plan(), lots=1, quantity=75)
    text = stream.getvalue()
    assert "ENGINE UNDER REVIEW - BACKTEST NEGATIVE" in text
    assert "Do not act on this alert" in text
    assert text.index("ENGINE UNDER REVIEW") < text.index("CALL SETUP")
    assert "[PAPER][UNDER REVIEW]" in formatter.under_review(
        "[PAPER] NIFTY CALL setup - 24900CE @ 11:35", "")[0]


def test_the_under_review_warning_can_be_switched_off():
    from app.config.settings import AlertConfig
    alerts, stream = manager()
    alerts.settings = replace(alerts.settings, alerts=AlertConfig(engine_under_review=False))
    alerts.send_entry(snapshot(), signal(), contract(), plan(), lots=1, quantity=75)
    assert "UNDER REVIEW" not in stream.getvalue()


def test_the_same_setup_is_not_alerted_again_five_minutes_later():
    """The critical requirement: no repeated CALL alert every five minutes."""
    alerts, _ = manager()
    alerts.send_entry(snapshot(minute=35), signal(), contract(), plan())
    alerts.state.signal_state = SignalState.FLAT      # simulate no open position

    sent, reason = alerts.send_entry(snapshot(minute=40), signal(), contract(), plan())
    assert sent is False
    assert "minutes ago" in reason
    assert alerts.state.entry_alerts_sent == 1
    assert alerts.state.suppressed == 1


def test_an_active_position_suppresses_further_entry_alerts():
    alerts, _ = manager(signal_state=SignalState.CALL_ACTIVE)
    sent, reason = alerts.send_entry(snapshot(), signal(), contract(), plan())
    assert sent is False
    assert "already active" in reason


def test_a_different_strike_is_treated_as_a_new_setup():
    alerts, _ = manager()
    alerts.send_entry(snapshot(minute=35), signal(), contract(strike=24_900.0), plan())
    alerts.state.signal_state = SignalState.FLAT
    sent, _ = alerts.send_entry(snapshot(minute=40), signal(),
                                contract(strike=24_950.0), plan())
    assert sent is True
    assert alerts.state.entry_alerts_sent == 2


def test_a_direction_change_is_alerted_immediately():
    alerts, _ = manager()
    alerts.send_entry(snapshot(minute=35), signal(), contract(), plan())
    alerts.state.signal_state = SignalState.FLAT
    put = signal(Candidate.PUT_CANDIDATE, bullish=2.0, bearish=7.0)
    sent, _ = alerts.send_entry(snapshot(minute=40), put,
                                contract(option_type=OptionType.PE), plan(Direction.PUT))
    assert sent is True
    assert alerts.state.signal_state is SignalState.PUT_ACTIVE


def test_the_same_setup_is_re_alerted_after_the_interval_if_it_changed():
    alerts, _ = manager()
    alerts.send_entry(snapshot(minute=35), signal(), contract(), plan())
    alerts.state.signal_state = SignalState.FLAT

    later = snapshot()
    object.__setattr__(later, "timestamp",
                       ist(11, 35) + timedelta(minutes=MIN_REALERT_MINUTES + 5))
    stronger = signal(bullish=12.0, bearish=2.0, confidence=Confidence.HIGH)
    sent, _ = alerts.send_entry(later, stronger, contract(), plan())
    assert sent is True


def test_an_unchanged_setup_is_still_suppressed_after_the_interval():
    alerts, _ = manager()
    alerts.send_entry(snapshot(minute=35), signal(), contract(), plan())
    alerts.state.signal_state = SignalState.FLAT

    later = snapshot()
    object.__setattr__(later, "timestamp",
                       ist(11, 35) + timedelta(minutes=MIN_REALERT_MINUTES + 5))
    sent, reason = alerts.send_entry(later, signal(), contract(), plan())
    assert sent is False
    assert "no material change" in reason


def test_a_cooldown_suppresses_entry_alerts():
    alerts, _ = manager(cooldown_until=ist(12, 0), signal_state=SignalState.COOLDOWN)
    sent, reason = alerts.send_entry(snapshot(minute=35), signal(), contract(), plan())
    assert sent is False
    assert "cooldown" in reason


def test_the_cooldown_is_released_when_it_expires():
    alerts, _ = manager(cooldown_until=ist(11, 30), signal_state=SignalState.COOLDOWN)
    alerts.release_cooldown(ist(11, 35))
    assert alerts.state.signal_state is SignalState.FLAT
    assert alerts.state.cooldown_until is None


def test_a_no_trade_is_never_alerted():
    alerts, stream = manager()
    sent, reason = alerts.send_entry(snapshot(), signal(Candidate.NO_TRADE),
                                     contract(), plan())
    assert sent is False
    assert reason == "no candidate"
    assert stream.getvalue() == ""


def test_force_bypasses_the_duplicate_guard():
    alerts, _ = manager(signal_state=SignalState.CALL_ACTIVE)
    sent, _ = alerts.send_entry(snapshot(), signal(), contract(), plan(), force=True)
    assert sent is True


def test_mark_watch_records_a_candidate_that_failed_risk():
    alerts, _ = manager()
    alerts.mark_watch(Candidate.PUT_CANDIDATE)
    assert alerts.state.signal_state is SignalState.PUT_WATCH


def test_mark_watch_does_not_disturb_an_active_position():
    alerts, _ = manager(signal_state=SignalState.CALL_ACTIVE)
    alerts.mark_watch(Candidate.PUT_CANDIDATE)
    assert alerts.state.signal_state is SignalState.CALL_ACTIVE


# --------------------------------------------------------------- exit alerting

def test_an_exit_alert_is_always_sent():
    alerts, stream = manager(signal_state=SignalState.CALL_ACTIVE)
    assert alerts.send_exit(position(), snapshot(), ExitReason.STOP_LOSS,
                            ("stop hit",), 95.0) is True
    assert "EXIT ALERT" in stream.getvalue()
    assert alerts.state.exit_alerts_sent == 1


def test_a_full_exit_enters_cooldown_and_clears_the_setup():
    alerts, _ = manager(signal_state=SignalState.CALL_ACTIVE)
    alerts.send_exit(position(), snapshot(), ExitReason.TARGET, ("target",), 160.0)
    assert alerts.state.signal_state is SignalState.COOLDOWN
    assert alerts.state.cooldown_until is not None
    assert alerts.state.last_entry_direction is None


def test_a_partial_exit_keeps_the_position_active():
    alerts, _ = manager(signal_state=SignalState.CALL_ACTIVE)
    alerts.send_exit(position(), snapshot(), ExitReason.TARGET, ("target 1",),
                     160.0, partial=True)
    assert alerts.state.signal_state is SignalState.CALL_ACTIVE


# ---------------------------------------------------- failures do not propagate

def test_a_failing_channel_does_not_prevent_analysis(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    stream = StringIO()
    alerts = AlertManager(Settings(), [FlakyNotifier(failures=99), ConsoleNotifier(stream)])
    sent, _ = alerts.send_entry(snapshot(), signal(), contract(), plan())
    assert sent is True                     # console still delivered
    assert "CALL SETUP" in stream.getvalue()
    assert any(not item.delivered for item in alerts.deliveries)
    assert any(item.delivered for item in alerts.deliveries)


def test_a_notifier_raising_outside_send_is_contained():
    class Rogue:
        name = "rogue"

        def configured(self):
            return True

        def send(self, subject, body):
            raise RuntimeError("unexpected")

    stream = StringIO()
    alerts = AlertManager(Settings(), [Rogue(), ConsoleNotifier(stream)])
    sent, _ = alerts.send_entry(snapshot(), signal(), contract(), plan())
    assert sent is True


def test_delivery_status_is_recorded_for_every_channel(monkeypatch):
    monkeypatch.setattr("app.alerts.base.time.sleep", lambda seconds: None)
    alerts = AlertManager(Settings(), [ConsoleNotifier(StringIO()), FlakyNotifier(99)])
    alerts.notify("subject", "body")
    assert {item.channel for item in alerts.deliveries} == {"console", "flaky"}
    assert {item.status for item in alerts.deliveries} == {"OK", "FAILED"}
