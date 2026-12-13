"""Offline tests of configuration precedence and safety boundaries."""

import pytest

from app.config.settings import ConfigurationError, Settings, load_settings


def test_defaults_without_env(tmp_path):
    settings = load_settings(tmp_path / "missing.env", environ={})
    assert settings.enable_live_trading is False
    assert settings.market_timezone == "Asia/Kolkata"


def test_environment_overrides_file_without_mutation(tmp_path):
    path = tmp_path / ".env"
    path.write_text("LOG_LEVEL=DEBUG\nAPP_ENV=test\n", encoding="utf-8")
    environment = {"LOG_LEVEL": "WARNING"}
    settings = load_settings(path, environ=environment)
    assert settings.log_level == "WARNING"
    assert settings.app_env == "test"
    assert environment == {"LOG_LEVEL": "WARNING"}


@pytest.mark.parametrize("value", ["True", "true", "1", "yes", "", "invalid"])
def test_live_trading_fails_closed(tmp_path, value):
    with pytest.raises(ConfigurationError):
        load_settings(tmp_path / "missing", {"ENABLE_LIVE_TRADING": value})


def test_direct_settings_cannot_enable_live_trading():
    with pytest.raises(ConfigurationError):
        Settings(enable_live_trading=True)


def test_secrets_are_literal_and_not_in_repr(tmp_path):
    path = tmp_path / ".env"
    path.write_text("UPSTOX_ACCESS_TOKEN='secret-${LITERAL}'\n", encoding="utf-8")
    settings = load_settings(path, {})
    assert settings.upstox_access_token == "secret-${LITERAL}"
    assert "secret-" not in repr(settings)


@pytest.mark.parametrize("key,value", [
    ("LOG_LEVEL", "VERBOSE"),
    ("APP_ENV", "unknown"),
    ("MARKET_TIMEZONE", "UTC"),
])
def test_invalid_settings(tmp_path, key, value):
    with pytest.raises(ConfigurationError):
        load_settings(tmp_path / "missing", {key: value})
