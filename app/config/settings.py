"""Load and validate configuration without exposing credentials.

Every adjustable strategy, risk, feed, alert, AI and storage parameter lives
here and is read from the environment. Modules must not embed magic numbers.
"""

from dataclasses import dataclass, field, fields, replace
from datetime import time as dtime
from pathlib import Path
from typing import Mapping
import os

from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ConfigurationError(ValueError):
    """A configuration value is invalid or unsupported."""


# --------------------------------------------------------------------- coercion

def _fail(key: str, expected: str) -> "ConfigurationError":
    # Deliberately never echoes the offending value: it may be a credential.
    return ConfigurationError(f"{key} is invalid. Expected {expected}.")


def _as_int(values: Mapping[str, str], key: str, default: int,
            minimum: int | None = None, maximum: int | None = None) -> int:
    raw = str(values.get(key, default) or default).strip()
    try:
        result = int(raw)
    except ValueError:
        raise _fail(key, "a whole number") from None
    if minimum is not None and result < minimum:
        raise _fail(key, f"a whole number >= {minimum}")
    if maximum is not None and result > maximum:
        raise _fail(key, f"a whole number <= {maximum}")
    return result


def _as_float(values: Mapping[str, str], key: str, default: float,
              minimum: float | None = None, maximum: float | None = None) -> float:
    raw = str(values.get(key, default) or default).strip()
    try:
        result = float(raw)
    except ValueError:
        raise _fail(key, "a number") from None
    if result != result or result in (float("inf"), float("-inf")):
        raise _fail(key, "a finite number")
    if minimum is not None and result < minimum:
        raise _fail(key, f"a number >= {minimum}")
    if maximum is not None and result > maximum:
        raise _fail(key, f"a number <= {maximum}")
    return result


def _as_bool(values: Mapping[str, str], key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip().lower()
    if text in {"true", "yes", "1", "on"}:
        return True
    if text in {"false", "no", "0", "off"}:
        return False
    raise _fail(key, "True or False")


def _as_time(values: Mapping[str, str], key: str, default: str) -> dtime:
    raw = str(values.get(key, default) or default).strip()
    parts = raw.split(":")
    if len(parts) != 2:
        raise _fail(key, "HH:MM in 24-hour form")
    try:
        hour, minute = int(parts[0]), int(parts[1])
        return dtime(hour=hour, minute=minute)
    except ValueError:
        raise _fail(key, "HH:MM in 24-hour form") from None


def _as_str(values: Mapping[str, str], key: str, default: str = "") -> str:
    raw = values.get(key, default)
    return default if raw is None else str(raw).strip()


def _as_choice(values: Mapping[str, str], key: str, default: str,
               allowed: set[str], lower: bool = True) -> str:
    raw = _as_str(values, key, default)
    text = raw.lower() if lower else raw.upper()
    if text not in allowed:
        raise _fail(key, "one of " + ", ".join(sorted(allowed)))
    return text


def _as_list(values: Mapping[str, str], key: str, default: str) -> tuple[str, ...]:
    raw = _as_str(values, key, default)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


# ----------------------------------------------------------------- sub-sections

@dataclass(frozen=True)
class InstrumentConfig:
    """What to analyse. Expiry is discovered dynamically unless overridden."""

    underlying_key: str = "NSE_INDEX|Nifty 50"
    vix_key: str = "NSE_INDEX|India VIX"
    expiry_override: str = ""
    strike_step: int = 50
    atm_strikes_each_side: int = 5
    # Skip expiries closer than this many calendar days. 1 avoids buying
    # same-day expiry options, whose premium decays fastest; 0 allows them.
    min_days_to_expiry: int = 1


@dataclass(frozen=True)
class FeedConfig:
    """Live feed behaviour and per-dataset freshness budgets."""

    mode: str = "full"
    stale_seconds: float = 20.0
    max_reconnect_seconds: float = 60.0
    option_chain_refresh_seconds: float = 60.0
    option_chain_stale_seconds: float = 180.0
    vix_stale_seconds: float = 300.0


@dataclass(frozen=True)
class StrategyConfig:
    """Indicator periods, structure sensitivity and evidence weights."""

    analysis_interval_minutes: int = 5
    ema_fast: int = 9
    ema_mid: int = 20
    ema_slow: int = 50
    rsi_period: int = 14
    atr_period: int = 14
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    opening_range_minutes: int = 15
    swing_lookback: int = 2
    swing_min_atr_fraction: float = 0.25
    structure_lookback_candles: int = 40
    min_range_atr_multiple: float = 1.0
    volume_lookback: int = 20

    weight_structure: float = 2.0
    weight_vwap: float = 1.0
    weight_ema: float = 1.0
    weight_momentum: float = 1.0
    weight_volume: float = 1.0
    weight_option_chain: float = 2.0
    weight_volatility: float = 1.0
    weight_levels: float = 1.0

    signal_min_score: float = 5.0
    signal_min_margin: float = 3.0
    breakout_min_room_atr: float = 0.8
    # Once the day's move in a trade's direction (from the session low for a
    # call, the session high for a put) exceeds this multiple of the one-day
    # move implied by ATM IV, entries need a pullback of EXTENDED_PULLBACK_ATR
    # from the day's extreme. 0 disables the check.
    max_expected_move_used: float = 1.0
    extended_pullback_atr: float = 0.5
    # Premium confirmation: when spot has moved at least
    # PREMIUM_CONFIRM_MIN_MOVE_ATR in the trade's favour since the previous
    # cycle, the chosen option must have gained at least this share of what
    # its delta implies. A lagging premium means sellers are absorbing the
    # move or IV is draining. 0 disables.
    premium_confirm_min_ratio: float = 0.4
    premium_confirm_min_move_atr: float = 0.25
    # IV rank: block new long-option entries while India VIX sits above this
    # percentile of its last year of daily closes. 0 disables.
    iv_rank_max_percentile: float = 90.0
    iv_rank_min_history_days: int = 60

    vix_low: float = 11.0
    vix_high: float = 18.0
    vix_extreme: float = 25.0

    def warmup_candles_needed(self) -> int:
        """Bars required before any indicator may be treated as READY."""
        return max(
            self.ema_slow * 2,
            self.macd_slow + self.macd_signal + 5,
            self.rsi_period * 3,
            self.atr_period * 3,
            self.structure_lookback_candles,
        )


@dataclass(frozen=True)
class RiskConfig:
    """Hard limits. The risk engine has absolute authority over these.

    On PAPER_CAPITAL: one NIFTY lot is 75 units, and an ATM option stopped out
    at roughly one ATR typically loses Rs 25-45 per unit, so a single lot risks
    about Rs 2,000-3,400. At MAX_RISK_PER_TRADE_PERCENT of 1.0, capital below
    roughly Rs 3,40,000 therefore cannot afford even one lot and every signal
    would be blocked as unaffordable. The default is set accordingly. Lower it
    only alongside a higher risk percentage, and expect the risk engine to say
    so plainly if the two are inconsistent.
    """

    paper_capital: float = 500_000.0
    max_risk_per_trade_percent: float = 1.0
    max_daily_loss_percent: float = 3.0
    max_trades_per_day: int = 4
    max_consecutive_losses: int = 2
    cooldown_after_loss_minutes: int = 20
    min_reward_risk: float = 1.5
    new_entry_start_time: dtime = dtime(9, 30)
    new_entry_cutoff_time: dtime = dtime(14, 45)
    mandatory_exit_time: dtime = dtime(15, 10)
    market_open_time: dtime = dtime(9, 15)
    market_close_time: dtime = dtime(15, 30)
    exchange_holidays: tuple[str, ...] = ()
    max_acceptable_spread_percent: float = 1.5
    min_option_oi: int = 50_000
    min_option_volume: int = 1_000
    # With a 1.2 ATR stop cap, a 2.0 ATR first target gives a reward/risk of
    # about 1.67 — comfortably clear of the 1.5 minimum. A 1.8 ATR target would
    # land exactly on the threshold and be rejected by rounding alone.
    stop_atr_multiple: float = 1.2
    target1_atr_multiple: float = 2.0
    target2_atr_multiple: float = 3.5
    trail_activate_atr_multiple: float = 1.5
    lot_size: int = 75
    # Soft exits (structure, VWAP, momentum, option-chain) do not fire until a
    # position has been held this long, unless it is already losing more than
    # half its planned risk. Hard stops, targets and the mandatory exit are
    # never delayed. Stops the system cutting trades on the first noisy bar.
    soft_exit_min_hold_minutes: int = 10
    # Statutory and broker charges on NIFTY options, as percentages of premium
    # turnover unless stated. Rates change by budget and circular: verify them
    # against a real contract note. Paper P&L is reported net of these.
    charges_enabled: bool = True
    brokerage_per_order: float = 20.0
    stt_sell_percent: float = 0.15
    exchange_txn_percent: float = 0.03503
    sebi_fee_percent: float = 0.0001
    stamp_duty_buy_percent: float = 0.003
    gst_percent: float = 18.0

    @property
    def max_loss_per_trade(self) -> float:
        return self.paper_capital * self.max_risk_per_trade_percent / 100.0

    @property
    def max_daily_loss(self) -> float:
        return self.paper_capital * self.max_daily_loss_percent / 100.0


@dataclass(frozen=True)
class AlertConfig:
    """Notification channels. Credentials come from the environment only."""

    channels: tuple[str, ...] = ("console",)
    require_remote: bool = False
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = field(default="", repr=False)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = field(default="", repr=False)
    smtp_password: str = field(default="", repr=False)
    smtp_use_tls: bool = True
    email_from: str = field(default="", repr=False)
    email_to: tuple[str, ...] = field(default=(), repr=False)
    # The production engine lost money on two years of real option prices
    # (docs/STRATEGY_LAB.md). While that stands, every engine entry alert says so.
    engine_under_review: bool = True

    def telegram_ready(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    def email_ready(self) -> bool:
        return bool(self.smtp_host and self.email_from and self.email_to)


@dataclass(frozen=True)
class AIConfig:
    """Secondary reasoning layer. Optional by design."""

    enabled: bool = False
    required: bool = False
    provider: str = "none"
    model: str = "claude-opus-5"
    anthropic_api_key: str = field(default="", repr=False)
    openai_api_key: str = field(default="", repr=False)
    timeout_seconds: float = 20.0
    max_calls_per_day: int = 60
    call_on_no_trade: bool = False

    def is_active(self) -> bool:
        if not self.enabled or self.provider == "none":
            return False
        if self.provider == "anthropic":
            return bool(self.anthropic_api_key)
        if self.provider == "openai":
            return bool(self.openai_api_key)
        return False


@dataclass(frozen=True)
class StorageConfig:
    """CSV-only persistence. No database."""

    data_dir: str = "data"
    log_dir: str = "logs"
    # 24 Oct (local runtime): research evidence may stay put when DATA_DIR moves.
    # Empty = <data_dir>/research (the previous behaviour). The frozen VX1 writer
    # always uses <project>/data/research, so a moved DATA_DIR needs
    # RESEARCH_DIR=data/research (checked by runtime_paths.check()).
    research_dir: str = ""
    log_max_bytes: int = 5_242_880
    log_backup_count: int = 5
    persist_option_chain: bool = True

    def data_path(self) -> Path:
        path = Path(self.data_dir)
        return path if path.is_absolute() else PROJECT_ROOT / path

    def log_path(self) -> Path:
        path = Path(self.log_dir)
        return path if path.is_absolute() else PROJECT_ROOT / path

    def research_path(self) -> Path:
        if not self.research_dir:
            return self.data_path() / "research"
        path = Path(self.research_dir)
        return path if path.is_absolute() else PROJECT_ROOT / path


@dataclass(frozen=True)
class LiveConfig:
    """Owner decision 7 Nov 2026: real orders mirror the paper engine when
    PAPER_MODE=false. Paper mode (the default) never builds an order client.
    The limits apply to the real account only; paper sizing is unchanged."""

    paper_mode: bool = True
    max_lots: int = 1
    max_trades_per_day: int = 2
    day_loss_limit: float = 3000.0
    day_profit_lock: float = 5000.0
    entry_timeout_seconds: int = 20
    # 12 Nov 2026: an entry BUY may follow the ask up to this far above the signal's
    # ask (priced at a fresh quote, repriced while unfilled); never further.
    entry_max_slippage_percent: float = 1.5
    # 13 Nov 2026 (rc-.41): repricing an unfilled entry sends a broker MODIFY, which has never
    # been exercised live. Off unless explicitly enabled; when off, no entry is ever modified.
    entry_reprice_enabled: bool = False
    # 13 Nov 2026 (rc-.42): the engine's real-money capital. A real entry's maximum spend (quantity
    # x the highest price the order may pay + buy charges) plus the engine's existing exposure must
    # fit inside it, whatever the broker account's total free margin. 0 blocks every real entry.
    capital_allocation: float = 30000.0
    exit_timeout_seconds: int = 15
    # The protective SELL is a stop-limit; its limit sits this far below the trigger.
    stop_limit_buffer_percent: float = 5.0
    # Exit SELL limits start this far below the bid so they fill like a market order.
    exit_limit_buffer_percent: float = 2.0
    # Orders only (never market data): e.g. http://user:pass@1.2.3.4:3128 on a static-IP server.
    order_proxy_url: str = field(default="", repr=False)

    @property
    def live(self) -> bool:
        return not self.paper_mode


# --------------------------------------------------------------------- settings

@dataclass(frozen=True)
class NewsConfig:
    """Optional, limited company-news context; never a trading trigger."""

    enabled: bool = False
    # Reliance, HDFC Bank. Corrected 2026-10-10: INE040H01021 was Suzlon Energy.
    instrument_keys: tuple[str, ...] = ("NSE_EQ|INE002A01018", "NSE_EQ|INE040A01034")
    refresh_seconds: int = 300
    cache_stale_seconds: int = 900
    max_age_hours: int = 24
    max_articles: int = 8

    def __post_init__(self):
        if not 1 <= len(self.instrument_keys) <= 30 or any(
            not key.startswith("NSE_EQ|") or len(key.split("|")) != 2
            or not key.split("|")[1] or any(c.isspace() for c in key)
            for key in self.instrument_keys
        ):
            raise ConfigurationError("NEWS_INSTRUMENT_KEYS requires 1–30 NSE equity keys.")
        if (self.refresh_seconds < 60 or self.cache_stale_seconds < self.refresh_seconds
                or not 1 <= self.max_age_hours <= 168 or not 1 <= self.max_articles <= 20):
            raise ConfigurationError("Invalid news refresh, freshness or article limits.")

@dataclass(frozen=True)
class MarketEvidenceConfig:
    """Market Evidence Layer v1 (app/market_evidence). Research context, never a gate.

    MARKET_EVIDENCE_MODE accepts off | shadow | observe_gate | active_gate. Only off
    and shadow exist in v1: either gate mode runs as shadow (effective_mode) and the
    downgrade is reported, so a config typo can never start blocking trades. Any
    other value fails at startup, like every other setting."""

    mode: str = "shadow"
    # AI context attachment: only "off" exists in v1 (the frozen decision-input
    # recorder cannot store the extra AI input, so replay could not reproduce it).
    ai_context: str = "off"
    config_path: str = ""

    @property
    def effective_mode(self) -> str:
        return "off" if self.mode == "off" else "shadow"

    @property
    def downgraded(self) -> bool:
        return self.mode in ("observe_gate", "active_gate")


@dataclass(frozen=True)
class Settings:
    """Immutable settings; secret values are excluded from representations."""

    app_env: str = "development"
    log_level: str = "INFO"
    enable_live_trading: bool = False
    market_timezone: str = "Asia/Kolkata"
    upstox_api_key: str = field(default="", repr=False)
    upstox_api_secret: str = field(default="", repr=False)
    upstox_access_token: str = field(default="", repr=False)
    upstox_redirect_uri: str = field(default="", repr=False)

    instruments: InstrumentConfig = field(default_factory=InstrumentConfig)
    feed: FeedConfig = field(default_factory=FeedConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    ai: AIConfig = field(default_factory=AIConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    news: NewsConfig = field(default_factory=NewsConfig)
    market_evidence: MarketEvidenceConfig = field(default_factory=MarketEvidenceConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    gift_enabled: bool = False
    # Paper-only forward test of strategy S3 (docs/STRATEGY_LAB.md).
    s3_forward_enabled: bool = True
    shadow_agents_enabled: bool = False
    shadow_max_calls_per_day: int = 15
    shadow_debate_enabled: bool = False
    shadow_debate_max_calls_per_day: int = 8
    # The shadow challenger must be an independent second opinion: a different
    # provider/model from the production reviewer. Same model, same data gives
    # the same answer and is skipped rather than paid for.
    shadow_challenger_provider: str = "anthropic"
    shadow_challenger_model: str = "claude-sonnet-5"
    # Paper entry-authorization policy (docs/END_TO_END_ENGINE_STABILIZATION.md).
    # "strict" is the deployed 21 Oct envelope: a remote SMTP receipt within 0.5 s
    # per entry, any AI deadline miss and any I/O deadline miss close entries for
    # the run. "recoverable" is a paper-only candidate that needs explicit owner
    # approval: a durably persisted, held entry intent released only after the
    # paper position is recorded; per-entry AI approval with a latch on repeated
    # actionable misses; I/O faults that clear after verified recovery. AI_REQUIRED,
    # stops, sizing, limits and cut-offs are identical under both.
    paper_entry_policy: str = "strict"

    def __post_init__(self) -> None:
        if self.enable_live_trading is not False:
            raise ConfigurationError(
                "Live trading is unavailable. Set ENABLE_LIVE_TRADING=False."
            )
        if self.app_env not in {"development", "test", "production"}:
            raise ConfigurationError("APP_ENV must be development, test, or production.")
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigurationError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL.")
        if self.market_timezone != "Asia/Kolkata":
            raise ConfigurationError("MARKET_TIMEZONE must be Asia/Kolkata.")
        self._validate_relationships()

    def _validate_relationships(self) -> None:
        """Catch combinations that are individually valid but jointly wrong."""
        strategy, risk = self.strategy, self.risk
        if not 0 <= self.shadow_max_calls_per_day <= 30:
            raise ConfigurationError("Shadow agent daily call budget must be 0–30.")
        if not 0 <= self.shadow_debate_max_calls_per_day <= 40:
            raise ConfigurationError("Shadow debate daily call budget must be 0–40.")
        if not 0.5 <= strategy.breakout_min_room_atr <= 0.8:
            raise ConfigurationError("Breakout clearance must be between 0.5 and 0.8 ATR.")
        if not (strategy.ema_fast < strategy.ema_mid < strategy.ema_slow):
            raise ConfigurationError("EMA periods must satisfy EMA_FAST < EMA_MID < EMA_SLOW.")
        if strategy.macd_fast >= strategy.macd_slow:
            raise ConfigurationError("MACD_FAST must be smaller than MACD_SLOW.")
        if 60 % strategy.analysis_interval_minutes != 0:
            raise ConfigurationError(
                "ANALYSIS_INTERVAL_MINUTES must divide 60 so candles align to the hour."
            )
        if strategy.signal_min_margin > strategy.signal_min_score:
            raise ConfigurationError("SIGNAL_MIN_MARGIN cannot exceed SIGNAL_MIN_SCORE.")
        if not (strategy.vix_low < strategy.vix_high < strategy.vix_extreme):
            raise ConfigurationError("Volatility bands must satisfy VIX_LOW < VIX_HIGH < VIX_EXTREME.")
        if not (risk.market_open_time <= risk.new_entry_start_time
                <= risk.new_entry_cutoff_time
                <= risk.mandatory_exit_time <= risk.market_close_time):
            raise ConfigurationError(
                "Session times must satisfy MARKET_OPEN <= NEW_ENTRY_START <= "
                "NEW_ENTRY_CUTOFF <= MANDATORY_EXIT <= MARKET_CLOSE."
            )
        if risk.target1_atr_multiple <= 0 or risk.stop_atr_multiple <= 0:
            raise ConfigurationError("STOP_ATR_MULTIPLE and TARGET1_ATR_MULTIPLE must be positive.")
        if risk.target2_atr_multiple < risk.target1_atr_multiple:
            raise ConfigurationError("TARGET2_ATR_MULTIPLE must be at least TARGET1_ATR_MULTIPLE.")
        if risk.max_daily_loss_percent < risk.max_risk_per_trade_percent:
            raise ConfigurationError(
                "MAX_DAILY_LOSS_PERCENT must be at least MAX_RISK_PER_TRADE_PERCENT."
            )
        if self.instruments.strike_step <= 0:
            raise ConfigurationError("STRIKE_STEP must be positive.")
        for channel in self.alerts.channels:
            if channel not in {"console", "telegram", "email"}:
                raise ConfigurationError("ALERT_CHANNEL entries must be console, telegram, or email.")
        if not self.alerts.channels:
            raise ConfigurationError("ALERT_CHANNEL must name at least one channel.")

    def redacted(self) -> dict[str, object]:
        """Safe snapshot for logging: credential fields are replaced, not shown."""
        result: dict[str, object] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            if item.repr is False:
                result[item.name] = "SET" if value else "UNSET"
            elif hasattr(value, "__dataclass_fields__"):
                nested = {}
                for sub in fields(value):
                    sub_value = getattr(value, sub.name)
                    nested[sub.name] = ("SET" if sub_value else "UNSET") if sub.repr is False else sub_value
                result[item.name] = nested
            else:
                result[item.name] = value
        return result

    def with_overrides(self, **changes: object) -> "Settings":
        """Return a validated copy. Used by tests and the replay engine."""
        return replace(self, **changes)  # type: ignore[arg-type]


def load_settings(
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Read project .env; process environment takes precedence, without mutation.

    An absent .env is allowed for the offline startup check.
    Interpolation is disabled so credential characters remain literal.
    """
    path = PROJECT_ROOT / ".env" if env_file is None else env_file
    values = dict(dotenv_values(path, interpolate=False)) if path.is_file() else {}
    values.update(os.environ if environ is None else environ)
    values = {key: value for key, value in values.items() if value is not None}

    live = _as_str(values, "ENABLE_LIVE_TRADING", "False").lower()
    if live not in {"true", "false"}:
        raise ConfigurationError("ENABLE_LIVE_TRADING must be True or False.")

    instruments = InstrumentConfig(
        underlying_key=_as_str(values, "UNDERLYING_INSTRUMENT_KEY", "NSE_INDEX|Nifty 50"),
        vix_key=_as_str(values, "VIX_INSTRUMENT_KEY", "NSE_INDEX|India VIX"),
        expiry_override=_as_str(values, "OPTION_EXPIRY_OVERRIDE", ""),
        strike_step=_as_int(values, "STRIKE_STEP", 50, minimum=1),
        atm_strikes_each_side=_as_int(values, "ATM_STRIKES_EACH_SIDE", 5, minimum=1, maximum=40),
        min_days_to_expiry=_as_int(values, "MIN_DAYS_TO_EXPIRY", 1, minimum=0, maximum=7),
    )

    feed = FeedConfig(
        mode=_as_choice(values, "FEED_MODE", "full", {"ltpc", "full", "option_greeks", "full_d30"}),
        stale_seconds=_as_float(values, "FEED_STALE_SECONDS", 20.0, minimum=1.0),
        max_reconnect_seconds=_as_float(values, "FEED_MAX_RECONNECT_SECONDS", 60.0, minimum=1.0),
        option_chain_refresh_seconds=_as_float(values, "OPTION_CHAIN_REFRESH_SECONDS", 60.0, minimum=5.0),
        option_chain_stale_seconds=_as_float(values, "OPTION_CHAIN_STALE_SECONDS", 180.0, minimum=10.0),
        vix_stale_seconds=_as_float(values, "VIX_STALE_SECONDS", 300.0, minimum=10.0),
    )

    strategy = StrategyConfig(
        analysis_interval_minutes=_as_int(values, "ANALYSIS_INTERVAL_MINUTES", 5, minimum=1, maximum=60),
        ema_fast=_as_int(values, "EMA_FAST", 9, minimum=2),
        ema_mid=_as_int(values, "EMA_MID", 20, minimum=3),
        ema_slow=_as_int(values, "EMA_SLOW", 50, minimum=4),
        rsi_period=_as_int(values, "RSI_PERIOD", 14, minimum=2),
        atr_period=_as_int(values, "ATR_PERIOD", 14, minimum=2),
        macd_fast=_as_int(values, "MACD_FAST", 12, minimum=2),
        macd_slow=_as_int(values, "MACD_SLOW", 26, minimum=3),
        macd_signal=_as_int(values, "MACD_SIGNAL", 9, minimum=2),
        opening_range_minutes=_as_int(values, "OPENING_RANGE_MINUTES", 15, minimum=1, maximum=120),
        swing_lookback=_as_int(values, "SWING_LOOKBACK", 2, minimum=1, maximum=10),
        swing_min_atr_fraction=_as_float(values, "SWING_MIN_ATR_FRACTION", 0.25, minimum=0.0),
        structure_lookback_candles=_as_int(values, "STRUCTURE_LOOKBACK_CANDLES", 40, minimum=10),
        min_range_atr_multiple=_as_float(values, "MIN_RANGE_ATR_MULTIPLE", 1.0, minimum=0.0),
        volume_lookback=_as_int(values, "VOLUME_LOOKBACK", 20, minimum=2),
        weight_structure=_as_float(values, "WEIGHT_STRUCTURE", 2.0, minimum=0.0),
        weight_vwap=_as_float(values, "WEIGHT_VWAP", 1.0, minimum=0.0),
        weight_ema=_as_float(values, "WEIGHT_EMA", 1.0, minimum=0.0),
        weight_momentum=_as_float(values, "WEIGHT_MOMENTUM", 1.0, minimum=0.0),
        weight_volume=_as_float(values, "WEIGHT_VOLUME", 1.0, minimum=0.0),
        weight_option_chain=_as_float(values, "WEIGHT_OPTION_CHAIN", 2.0, minimum=0.0),
        weight_volatility=_as_float(values, "WEIGHT_VOLATILITY", 1.0, minimum=0.0),
        weight_levels=_as_float(values, "WEIGHT_LEVELS", 1.0, minimum=0.0),
        signal_min_score=_as_float(values, "SIGNAL_MIN_SCORE", 5.0, minimum=0.0),
        signal_min_margin=_as_float(values, "SIGNAL_MIN_MARGIN", 3.0, minimum=0.0),
        max_expected_move_used=_as_float(values, "MAX_EXPECTED_MOVE_USED", 1.0,
                                         minimum=0.0, maximum=5.0),
        extended_pullback_atr=_as_float(values, "EXTENDED_PULLBACK_ATR", 0.5,
                                        minimum=0.0, maximum=5.0),
        premium_confirm_min_ratio=_as_float(values, "PREMIUM_CONFIRM_MIN_RATIO", 0.4,
                                            minimum=0.0, maximum=1.5),
        premium_confirm_min_move_atr=_as_float(values, "PREMIUM_CONFIRM_MIN_MOVE_ATR", 0.25,
                                               minimum=0.05, maximum=5.0),
        iv_rank_max_percentile=_as_float(values, "IV_RANK_MAX_PERCENTILE", 90.0,
                                         minimum=0.0, maximum=100.0),
        iv_rank_min_history_days=_as_int(values, "IV_RANK_MIN_HISTORY_DAYS", 60,
                                         minimum=10, maximum=1000),
        vix_low=_as_float(values, "VIX_LOW", 11.0, minimum=0.0),
        vix_high=_as_float(values, "VIX_HIGH", 18.0, minimum=0.0),
        vix_extreme=_as_float(values, "VIX_EXTREME", 25.0, minimum=0.0),
    )

    risk = RiskConfig(
        paper_capital=_as_float(values, "PAPER_CAPITAL", 500_000.0, minimum=1.0),
        max_risk_per_trade_percent=_as_float(values, "MAX_RISK_PER_TRADE_PERCENT", 1.0, minimum=0.01, maximum=100.0),
        max_daily_loss_percent=_as_float(values, "MAX_DAILY_LOSS_PERCENT", 3.0, minimum=0.01, maximum=100.0),
        max_trades_per_day=_as_int(values, "MAX_TRADES_PER_DAY", 4, minimum=0),
        max_consecutive_losses=_as_int(values, "MAX_CONSECUTIVE_LOSSES", 2, minimum=1),
        cooldown_after_loss_minutes=_as_int(values, "COOLDOWN_AFTER_LOSS_MINUTES", 20, minimum=0),
        min_reward_risk=_as_float(values, "MIN_REWARD_RISK", 1.5, minimum=0.1),
        new_entry_start_time=_as_time(values, "NEW_ENTRY_START_TIME", "09:30"),
        new_entry_cutoff_time=_as_time(values, "NEW_ENTRY_CUTOFF_TIME", "14:45"),
        mandatory_exit_time=_as_time(values, "MANDATORY_EXIT_TIME", "15:10"),
        market_open_time=_as_time(values, "MARKET_OPEN_TIME", "09:15"),
        market_close_time=_as_time(values, "MARKET_CLOSE_TIME", "15:30"),
        exchange_holidays=_as_list(values, "EXCHANGE_HOLIDAYS", ""),
        max_acceptable_spread_percent=_as_float(values, "MAX_ACCEPTABLE_SPREAD_PERCENT", 1.5, minimum=0.0),
        min_option_oi=_as_int(values, "MIN_OPTION_OI", 50_000, minimum=0),
        min_option_volume=_as_int(values, "MIN_OPTION_VOLUME", 1_000, minimum=0),
        stop_atr_multiple=_as_float(values, "STOP_ATR_MULTIPLE", 1.2, minimum=0.1),
        target1_atr_multiple=_as_float(values, "TARGET1_ATR_MULTIPLE", 2.0, minimum=0.1),
        target2_atr_multiple=_as_float(values, "TARGET2_ATR_MULTIPLE", 3.5, minimum=0.1),
        trail_activate_atr_multiple=_as_float(values, "TRAIL_ACTIVATE_ATR_MULTIPLE", 1.5, minimum=0.1),
        lot_size=_as_int(values, "LOT_SIZE", 75, minimum=1),
        soft_exit_min_hold_minutes=_as_int(values, "SOFT_EXIT_MIN_HOLD_MINUTES", 10,
                                           minimum=0, maximum=120),
        charges_enabled=_as_bool(values, "CHARGES_ENABLED", True),
        brokerage_per_order=_as_float(values, "BROKERAGE_PER_ORDER", 20.0, minimum=0.0),
        stt_sell_percent=_as_float(values, "STT_SELL_PERCENT", 0.15, minimum=0.0, maximum=5.0),
        exchange_txn_percent=_as_float(values, "EXCHANGE_TXN_PERCENT", 0.03503,
                                       minimum=0.0, maximum=5.0),
        sebi_fee_percent=_as_float(values, "SEBI_FEE_PERCENT", 0.0001, minimum=0.0, maximum=1.0),
        stamp_duty_buy_percent=_as_float(values, "STAMP_DUTY_BUY_PERCENT", 0.003,
                                         minimum=0.0, maximum=1.0),
        gst_percent=_as_float(values, "GST_PERCENT", 18.0, minimum=0.0, maximum=50.0),
    )

    alerts = AlertConfig(
        require_remote=_as_bool(values, "REQUIRE_REMOTE_ALERTS", False),
        channels=_as_list(values, "ALERT_CHANNEL", "console"),
        telegram_bot_token=_as_str(values, "TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_as_str(values, "TELEGRAM_CHAT_ID"),
        smtp_host=_as_str(values, "SMTP_HOST"),
        smtp_port=_as_int(values, "SMTP_PORT", 587, minimum=1, maximum=65535),
        smtp_username=_as_str(values, "SMTP_USERNAME"),
        smtp_password=_as_str(values, "SMTP_PASSWORD"),
        smtp_use_tls=_as_bool(values, "SMTP_USE_TLS", True),
        email_from=_as_str(values, "EMAIL_FROM"),
        email_to=_as_list(values, "EMAIL_TO", ""),
        engine_under_review=_as_bool(values, "ENGINE_UNDER_REVIEW", True),
    )

    ai = AIConfig(
        required=_as_bool(values, "AI_REQUIRED", False),
        enabled=_as_bool(values, "AI_ENABLED", False),
        provider=_as_choice(values, "AI_PROVIDER", "none", {"none", "anthropic", "openai"}),
        model=_as_str(values, "AI_MODEL", "claude-opus-5"),
        anthropic_api_key=_as_str(values, "ANTHROPIC_API_KEY"),
        openai_api_key=_as_str(values, "OPENAI_API_KEY"),
        timeout_seconds=_as_float(values, "AI_TIMEOUT_SECONDS", 20.0, minimum=1.0),
        max_calls_per_day=_as_int(values, "AI_MAX_CALLS_PER_DAY", 60, minimum=0),
        call_on_no_trade=_as_bool(values, "AI_ON_NO_TRADE", False),
    )

    storage = StorageConfig(
        data_dir=_as_str(values, "DATA_DIR", "data") or "data",
        log_dir=_as_str(values, "LOG_DIR", "logs") or "logs",
        research_dir=_as_str(values, "RESEARCH_DIR", "") or "",
        log_max_bytes=_as_int(values, "LOG_MAX_BYTES", 5_242_880, minimum=4096),
        log_backup_count=_as_int(values, "LOG_BACKUP_COUNT", 5, minimum=0),
        persist_option_chain=_as_bool(values, "PERSIST_OPTION_CHAIN", True),
    )

    return Settings(
        app_env=_as_str(values, "APP_ENV", "development").lower(),
        log_level=_as_str(values, "LOG_LEVEL", "INFO").upper(),
        enable_live_trading=live == "true",
        market_timezone=_as_str(values, "MARKET_TIMEZONE", "Asia/Kolkata"),
        upstox_api_key=_as_str(values, "UPSTOX_API_KEY"),
        upstox_api_secret=_as_str(values, "UPSTOX_API_SECRET"),
        upstox_access_token=_as_str(values, "UPSTOX_ACCESS_TOKEN"),
        upstox_redirect_uri=_as_str(values, "UPSTOX_REDIRECT_URI"),
        instruments=instruments,
        feed=feed,
        strategy=strategy,
        risk=risk,
        alerts=alerts,
        ai=ai,
        storage=storage,
        gift_enabled=_as_bool(values, "GIFT_NIFTY_ENABLED", False),
        s3_forward_enabled=_as_bool(values, "S3_FORWARD_ENABLED", True),
        shadow_agents_enabled=_as_bool(values, "SHADOW_AGENTS_ENABLED", False),
        shadow_max_calls_per_day=_as_int(values, "SHADOW_MAX_CALLS_PER_DAY", 15, minimum=0, maximum=30),
        shadow_debate_enabled=_as_bool(values, "SHADOW_DEBATE_ENABLED", False),
        shadow_debate_max_calls_per_day=_as_int(values, "SHADOW_DEBATE_MAX_CALLS_PER_DAY", 8, minimum=0, maximum=40),
        shadow_challenger_provider=_as_choice(values, "SHADOW_CHALLENGER_PROVIDER", "anthropic",
                                              {"anthropic", "openai"}),
        shadow_challenger_model=_as_str(values, "SHADOW_CHALLENGER_MODEL", "claude-sonnet-5"),
        paper_entry_policy=_as_choice(values, "PAPER_ENTRY_POLICY", "strict", {"strict", "recoverable"}),
        market_evidence=MarketEvidenceConfig(
            mode=_as_choice(values, "MARKET_EVIDENCE_MODE", "shadow",
                            {"off", "shadow", "observe_gate", "active_gate"}),
            ai_context=_as_choice(values, "MARKET_EVIDENCE_AI_CONTEXT", "off", {"off"}),
            config_path=_as_str(values, "MARKET_EVIDENCE_CONFIG", ""),
        ),
        news=NewsConfig(
            enabled=_as_bool(values, "NEWS_ENABLED", False),
            instrument_keys=_as_list(values, "NEWS_INSTRUMENT_KEYS", "NSE_EQ|INE002A01018,NSE_EQ|INE040A01034"),
            refresh_seconds=_as_int(values, "NEWS_REFRESH_SECONDS", 300, minimum=60),
            cache_stale_seconds=_as_int(values, "NEWS_CACHE_STALE_SECONDS", 900, minimum=60),
            max_age_hours=_as_int(values, "NEWS_MAX_AGE_HOURS", 24, minimum=1, maximum=168),
            max_articles=_as_int(values, "NEWS_MAX_ARTICLES", 8, minimum=1, maximum=20),
        ),
        live=LiveConfig(
            paper_mode=_as_bool(values, "PAPER_MODE", True),
            max_lots=_as_int(values, "LIVE_MAX_LOTS", 1, minimum=1, maximum=10),
            max_trades_per_day=_as_int(values, "LIVE_MAX_TRADES_PER_DAY", 2, minimum=1, maximum=10),
            day_loss_limit=_as_float(values, "LIVE_DAY_LOSS_LIMIT", 3000.0, minimum=100.0),
            day_profit_lock=_as_float(values, "LIVE_DAY_PROFIT_LOCK", 5000.0, minimum=100.0),
            entry_timeout_seconds=_as_int(values, "LIVE_ENTRY_TIMEOUT_SECONDS", 20, minimum=5, maximum=120),
            entry_max_slippage_percent=_as_float(values, "LIVE_ENTRY_MAX_SLIPPAGE_PERCENT", 1.5,
                                                 minimum=0.0, maximum=5.0),
            # Strict: true/yes/1/on or false/no/0/off; absent or empty = False; anything else
            # is a ConfigurationError (the engine does not start on an ambiguous value).
            entry_reprice_enabled=_as_bool(values, "LIVE_ENTRY_REPRICE_ENABLED", False),
            # Rupees; a number in 0..1,00,00,000 or a ConfigurationError (the engine does not start).
            capital_allocation=_as_float(values, "LIVE_CAPITAL_ALLOCATION", 30000.0,
                                         minimum=0.0, maximum=10_000_000.0),
            exit_timeout_seconds=_as_int(values, "LIVE_EXIT_TIMEOUT_SECONDS", 15, minimum=5, maximum=60),
            stop_limit_buffer_percent=_as_float(values, "LIVE_STOP_LIMIT_BUFFER_PERCENT", 5.0,
                                                minimum=0.5, maximum=20.0),
            exit_limit_buffer_percent=_as_float(values, "LIVE_EXIT_LIMIT_BUFFER_PERCENT", 2.0,
                                                minimum=0.0, maximum=10.0),
            order_proxy_url=_as_str(values, "ORDER_PROXY_URL"),
        ),
    )
