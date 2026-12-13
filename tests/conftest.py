"""Shared test fixtures. No test in this suite touches the network."""

import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config.settings import Settings  # noqa: E402
from app.market_data.models import Candle, OptionLeg, OptionStrike, OptionType, Tick  # noqa: E402
from app.utils.time_utils import IST  # noqa: E402


TRADING_DAY = date(2026, 9, 28)


@pytest.fixture(autouse=True)
def _block_network_in_unit_tests(monkeypatch):
    """An accidentally unmocked external request must fail locally."""
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("Unit tests must not open network connections; inject a fake transport")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture(autouse=True)
def _guard_real_dotenv_writes(monkeypatch):
    """Fail loudly, not silently, if a test writes to the real project `.env`.

    A test once forgot to inject `app.alerts.setup`'s `env_writer`/`loader`
    parameters and, through the default `_write_env`, wrote a real value into
    this repository's `.env` (`TELEGRAM_CHAT_ID`). Any code path that reaches
    for the project `.env` during a test run is a bug worth stopping on
    immediately, so `dotenv.set_key` is blocked here — every legitimate test
    already injects its own fake writer/loader and never calls this.
    """
    import dotenv

    def _forbidden(*args, **kwargs):
        raise AssertionError(
            "A test tried to write to the real .env via dotenv.set_key(). "
            "Inject a fake env_writer/loader instead of using the default.")

    monkeypatch.setattr(dotenv, "set_key", _forbidden)


def ist(hour: int, minute: int, second: int = 0, day: date = TRADING_DAY) -> datetime:
    """An IST timestamp on the canonical test trading day."""
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=IST)


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Settings with defaults, writing all artefacts under a temp directory."""
    from app.config.settings import StorageConfig

    return Settings(storage=StorageConfig(
        data_dir=str(tmp_path / "data"), log_dir=str(tmp_path / "logs"),
    ))


@pytest.fixture
def make_tick():
    def build(price: float, minute: int, second: int = 0, hour: int = 9,
              key: str = "NSE_INDEX|Nifty 50", volume: int | None = None,
              **extra) -> Tick:
        return Tick(instrument_key=key, timestamp=ist(hour, minute, second),
                    last_price=price, volume_today=volume, **extra)
    return build


@pytest.fixture
def make_candle():
    def build(minute: int, open_: float, high: float, low: float, close: float,
              hour: int = 9, volume: int = 0, interval: int = 5,
              key: str = "NSE_INDEX|Nifty 50", closed: bool = True) -> Candle:
        return Candle(instrument_key=key, start=ist(hour, minute),
                      interval_minutes=interval, open=open_, high=high, low=low,
                      close=close, volume=volume, turnover=close * volume,
                      closed=closed)
    return build


@pytest.fixture
def rising_candles(make_candle):
    """Closed 5-minute bars in a clean uptrend.

    The count must exceed StrategyConfig.warmup_candles_needed() (100 with the
    default periods) so `TechnicalSnapshot.ready` can become True.
    """
    candles = []
    price = 24_500.0
    start = datetime(2026, 9, 28, 9, 15, tzinfo=IST)
    for index in range(120):
        moment = start + timedelta(minutes=5 * index)
        open_ = price
        close = price + 6.0
        candles.append(Candle(
            instrument_key="NSE_INDEX|Nifty 50", start=moment, interval_minutes=5,
            open=open_, high=close + 3.0, low=open_ - 2.0, close=close,
            volume=0, turnover=0.0, closed=True,
        ))
        price = close
    return candles


@pytest.fixture
def falling_candles(rising_candles):
    """The mirror image, for symmetry checks on every directional rule."""
    pivot = 24_500.0
    mirrored = []
    for candle in rising_candles:
        mirrored.append(Candle(
            instrument_key=candle.instrument_key, start=candle.start,
            interval_minutes=candle.interval_minutes,
            open=2 * pivot - candle.open, high=2 * pivot - candle.low,
            low=2 * pivot - candle.high, close=2 * pivot - candle.close,
            volume=candle.volume, turnover=candle.turnover, closed=True,
        ))
    return mirrored


def leg(option_type: OptionType, ltp: float, oi: float, prev_oi: float,
        volume: int = 500_000, iv: float = 14.0, delta: float | None = None,
        bid: float | None = None, ask: float | None = None,
        key: str = "NSE_FO|00000") -> OptionLeg:
    """An option leg with realistic, internally consistent liquidity."""
    if bid is None:
        bid = round(ltp * 0.998, 2)
    if ask is None:
        ask = round(ltp * 1.002, 2)
    return OptionLeg(
        instrument_key=key, option_type=option_type, last_price=ltp,
        close_price=ltp * 0.95, open_interest=oi, previous_open_interest=prev_oi,
        volume=volume, bid_price=bid, ask_price=ask, bid_qty=1500, ask_qty=1500,
        implied_volatility=iv, delta=delta, gamma=0.0004, theta=-8.0, vega=5.0,
    )


@pytest.fixture
def make_strike():
    def build(strike: float, call_ltp: float, put_ltp: float,
              call_oi: float, put_oi: float,
              call_prev_oi: float | None = None, put_prev_oi: float | None = None,
              expiry: str = "2026-10-01", **kwargs) -> OptionStrike:
        return OptionStrike(
            strike=strike, expiry=expiry,
            call=leg(OptionType.CE, call_ltp, call_oi,
                     call_oi if call_prev_oi is None else call_prev_oi,
                     key=f"NSE_FO|CE{int(strike)}", **kwargs),
            put=leg(OptionType.PE, put_ltp, put_oi,
                    put_oi if put_prev_oi is None else put_prev_oi,
                    key=f"NSE_FO|PE{int(strike)}", **kwargs),
        )
    return build
