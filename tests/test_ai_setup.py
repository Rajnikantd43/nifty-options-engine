"""AI-layer setup: `app/analysis/ai_setup.py` and the `setup-ai` CLI command.

Every external effect is injected — the key prompt, the `.env` writer, the
settings reload, and the verification call. No test here imports `anthropic`,
opens a socket, or blocks on terminal input. `default_verify` (the one
function that does touch the real SDK and the real network) is exercised only
through its own exception-mapping logic, never by actually calling Anthropic.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis import ai_setup
from app.config.settings import AIConfig, Settings
from app.utils.env_setup import SetupReport


ROOT = Path(__file__).resolve().parents[1]


class FakeEnv:
    """Records every write; nothing ever touches a real file."""

    def __init__(self, fail_keys: set[str] = frozenset()) -> None:
        self.values: dict[str, str] = {}
        self.fail_keys = fail_keys

    def write(self, key: str, value: str) -> None:
        if key in self.fail_keys:
            raise OSError(f"simulated failure writing {key}")
        self.values[key] = value


def loader_for(base: Settings, env: FakeEnv):
    """A settings loader that overlays the fake env's writes onto `base`."""

    def load() -> Settings:
        ai = base.ai
        overlaid = {"ANTHROPIC_API_KEY", "AI_ENABLED", "AI_PROVIDER"}
        if overlaid & set(env.values):
            ai = AIConfig(
                enabled=env.values.get("AI_ENABLED", str(base.ai.enabled)) in
                        ("True", "true", True),
                provider=env.values.get("AI_PROVIDER", base.ai.provider),
                model=base.ai.model,
                anthropic_api_key=env.values.get("ANTHROPIC_API_KEY",
                                                 base.ai.anthropic_api_key),
                openai_api_key=base.ai.openai_api_key,
                timeout_seconds=base.ai.timeout_seconds,
                max_calls_per_day=base.ai.max_calls_per_day,
                call_on_no_trade=base.ai.call_on_no_trade,
            )
        return base.with_overrides(ai=ai)
    return load


def ok_verify(api_key: str, model: str) -> tuple[bool, str]:
    return True, f"Verified — {model} replied: OK"


def failing_verify(message: str):
    def verify(api_key: str, model: str) -> tuple[bool, str]:
        return False, message
    return verify


def recording_verify(seen: list):
    def verify(api_key: str, model: str) -> tuple[bool, str]:
        seen.append((api_key, model))
        return True, "Verified — OK"
    return verify


def anthropic_settings(**overrides) -> Settings:
    base = dict(enabled=True, provider="anthropic", model="claude-opus-5")
    base.update(overrides)
    return Settings(ai=AIConfig(**base))


# ------------------------------------------------------------------- run()

def test_run_without_a_provider_configured_gives_instructions():
    report = ai_setup.run(Settings())      # provider="none" by default
    assert report.ok is False
    assert "AI_PROVIDER=anthropic" in report.render()
    assert report.deliveries == []


def test_run_reports_current_configuration_at_the_top():
    report = ai_setup.run(Settings())
    assert "AI_ENABLED:  False" in report.render()
    assert "AI_PROVIDER: none" in report.render()
    assert "AI_MODEL:    claude-opus-5" in report.render()


def test_run_with_openai_provider_only_checks_that_path():
    settings = Settings(ai=AIConfig(provider="openai"))
    report = ai_setup.run(settings)
    assert "OPENAI_API_KEY" in report.render()
    assert "OPENAI_API_KEY missing" in report.problems
    assert "setup-ai --token" in report.render()


def test_run_with_openai_key_already_set_reports_no_problem():
    settings = Settings(ai=AIConfig(enabled=True, provider="openai", openai_api_key="sk-openai-fake"))
    report = ai_setup.run(settings, verify=ok_verify)
    assert report.ok is True
    assert "SET" in report.render()
    assert "sk-openai-fake" not in report.render()


def test_run_without_a_prompt_and_no_key_gives_instructions():
    settings = anthropic_settings()
    report = ai_setup.run(settings, key_prompt=None)
    assert report.ok is False
    assert "ANTHROPIC_API_KEY missing" in report.problems
    assert "setup-ai --token" in report.render()


def test_run_rejects_a_key_not_shaped_like_an_anthropic_key():
    settings = anthropic_settings()
    env = FakeEnv()
    report = ai_setup.run(settings, key_prompt=lambda p: "not-a-real-key",
                          env_writer=env.write, loader=loader_for(settings, env))
    assert "ANTHROPIC_API_KEY invalid" in report.problems
    assert env.values == {}


def test_run_rejects_an_empty_key():
    settings = anthropic_settings()
    report = ai_setup.run(settings, key_prompt=lambda p: "   ")
    assert "ANTHROPIC_API_KEY invalid" in report.problems


def test_run_saves_a_valid_looking_key_and_verifies_it():
    settings = anthropic_settings()
    env = FakeEnv()
    report = ai_setup.run(
        settings, key_prompt=lambda p: "sk-ant-fake0000000000000000000",
        env_writer=env.write, loader=loader_for(settings, env), verify=ok_verify)
    assert env.values["ANTHROPIC_API_KEY"] == "sk-ant-fake0000000000000000000"
    assert "Key saved to .env (not displayed)" in report.render()
    assert "sk-ant-fake0000000000000000000" not in report.render()
    assert "Verified" in report.render()
    assert report.ok is True


def test_run_never_writes_ai_enabled_or_provider_if_already_correct():
    settings = anthropic_settings()   # enabled=True, provider=anthropic already
    env = FakeEnv()
    ai_setup.run(settings, key_prompt=lambda p: "sk-ant-fake0000000000000000000",
                env_writer=env.write, loader=loader_for(settings, env), verify=ok_verify)
    assert "AI_ENABLED" not in env.values
    assert "AI_PROVIDER" not in env.values


def test_run_enables_ai_and_sets_the_provider_when_starting_from_scratch():
    settings = Settings()   # enabled=False, provider="none"
    env = FakeEnv()
    ai_setup.run(settings, key_prompt=lambda p: "sk-ant-fake0000000000000000000",
                env_writer=env.write, loader=loader_for(settings, env), verify=ok_verify)
    assert env.values["AI_ENABLED"] == "True"
    assert env.values["AI_PROVIDER"] == "anthropic"


def test_run_skips_the_prompt_when_a_key_already_exists():
    settings = anthropic_settings(anthropic_api_key="existing-key-value")
    called = []
    report = ai_setup.run(settings, key_prompt=lambda p: called.append(1) or "ignored",
                          verify=ok_verify)
    assert called == []
    assert "ANTHROPIC_API_KEY: SET" in report.render()
    assert "existing-key-value" not in report.render()


def test_run_calls_verify_with_the_configured_model():
    settings = anthropic_settings(anthropic_api_key="existing-key", model="claude-sonnet-5")
    seen = []
    ai_setup.run(settings, verify=recording_verify(seen))
    assert seen == [("existing-key", "claude-sonnet-5")]


def test_run_reports_a_verification_failure_as_a_problem():
    settings = anthropic_settings(anthropic_api_key="existing-key")
    report = ai_setup.run(settings, verify=failing_verify(
        "Anthropic rejected the API key (authentication failed)."))
    assert report.ok is False
    assert "Anthropic verification call failed" in report.problems
    assert "authentication failed" in report.render()


def test_run_survives_a_failed_env_write_for_the_key():
    settings = anthropic_settings()
    env = FakeEnv(fail_keys={"ANTHROPIC_API_KEY"})
    report = ai_setup.run(settings, key_prompt=lambda p: "sk-ant-fake0000000000000000000",
                          env_writer=env.write, loader=loader_for(settings, env))
    assert "could not save the Anthropic API key" in report.problems
    assert "Could not write .env" in report.render()


def test_run_success_message_gives_restart_instructions():
    settings = anthropic_settings(anthropic_api_key="existing-key")
    report = ai_setup.run(settings, verify=ok_verify)
    assert "AI layer is configured and verified" in report.render()
    assert "data\\STOP" in report.render()


def test_run_failure_message_asks_to_fix_and_retry():
    settings = anthropic_settings()
    report = ai_setup.run(settings, key_prompt=None)
    assert "Fix the items above and run this command again" in report.render()


def test_run_default_settings_field_is_populated():
    settings = anthropic_settings(anthropic_api_key="existing-key")
    report = ai_setup.run(settings, verify=ok_verify)
    assert report.settings is not None
    assert report.settings.ai.anthropic_api_key == "existing-key"


def test_run_rejects_an_unrecognised_provider():
    settings = Settings(ai=AIConfig(provider="some-future-provider"))
    report = ai_setup.run(settings)
    assert report.ok is False
    assert "unrecognised AI_PROVIDER" in report.problems[0]


def test_setup_report_never_receives_a_raw_key():
    settings = anthropic_settings()
    env = FakeEnv()
    report = ai_setup.run(
        settings, key_prompt=lambda p: "sk-ant-supersecretvalue12345",
        env_writer=env.write, loader=loader_for(settings, env), verify=ok_verify)
    assert "supersecretvalue" not in report.render()


# -------------------------------------------------------------- default_verify

def test_default_verify_reports_a_clear_message_when_anthropic_is_missing(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "anthropic":
            raise ImportError("No module named 'anthropic'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    ok, message = ai_setup.default_verify("sk-ant-whatever", "claude-opus-5")
    assert ok is False
    assert "pip install anthropic" in message


def test_default_verify_never_echoes_the_api_key_on_any_outcome(monkeypatch):
    """Whatever default_verify returns, the key itself must not be in it."""
    pytest.importorskip("anthropic")
    import anthropic
    from unittest.mock import Mock

    fake_response = Mock()
    fake_response.status_code = 401
    fake_response.headers = {}
    fake_response.request = Mock()

    class ExplodingClient:
        def __init__(self, api_key, timeout):
            self.messages = self

        def create(self, **kwargs):
            raise anthropic.AuthenticationError(
                "invalid x-api-key", response=fake_response, body=None)

    monkeypatch.setattr(anthropic, "Anthropic", ExplodingClient)
    ok, message = ai_setup.default_verify("sk-ant-thisshouldneverappear", "claude-opus-5")
    assert ok is False
    assert "thisshouldneverappear" not in message
    assert "authentication failed" in message


# ----------------------------------------------------------------- CLI wiring

def run_cli(args: list[str], timeout: float = 20.0,
           extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run the real CLI as a subprocess.

    `extra_env` is layered over the current process environment, which
    `load_settings()` prefers over the real `.env` file. Tests use this to
    force a specific, safe AI configuration for the subprocess without ever
    depending on whatever is actually configured in the repository's `.env` —
    so a regression test stays valid, and stays network-free and cost-free, no
    matter whether a real Anthropic key has since been configured for live use.
    """
    import os

    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return subprocess.run([sys.executable, "main.py", *args],
                          cwd=ROOT, capture_output=True, text=True,
                          timeout=timeout, env=env)


def test_setup_ai_cli_help_documents_the_command_and_flag():
    result = run_cli(["--help"])
    assert result.returncode == 0
    assert "setup-ai" in result.stdout
    assert "--token" in result.stdout


def test_setup_ai_cli_returns_without_a_token_flag_and_does_not_hang():
    """Same isatty() hang class this project fixed once already for setup-alerts:
    the no-flag path must never block on input.

    AI_PROVIDER and ANTHROPIC_API_KEY are forced via the subprocess environment
    so this test can never make a real (billed) API call, regardless of what is
    actually configured in the repository's .env for live use.
    """
    result = run_cli(["setup-ai"], timeout=15.0,
                     extra_env={"AI_PROVIDER": "none", "ANTHROPIC_API_KEY": ""})
    assert result.returncode == 1
    assert "AI layer setup" in result.stdout
    assert "AI_PROVIDER=anthropic" in result.stdout


def test_setup_ai_cli_with_anthropic_selected_but_no_key_gives_instructions_and_does_not_hang():
    """The other safe, no-flag, no-network path: provider chosen, key absent."""
    result = run_cli(["setup-ai"], timeout=15.0,
                     extra_env={"AI_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": ""})
    assert result.returncode == 1
    assert "ANTHROPIC_API_KEY is not set" in result.stdout
    assert "setup-ai --token" in result.stdout
