"""Interactive AI-layer setup.

Mirrors `app/alerts/setup.py` and shares its building blocks via
`app/utils/env_setup.py`. Every external effect is injectable — the API-key
prompt, the `.env` writer, the settings reload, and the verification call
itself — so this module is fully testable without a terminal, a real `.env`
file, or a network call.

The Anthropic API key is read through a hidden prompt and written straight to
`.env`. It is never echoed, never logged, and never printed back — the report
only ever says SET or NOT SET.

Verification makes one real, minimal request (`max_tokens=8`, a one-word
reply) to prove the key and model actually work, rather than merely checking
that a string is present. It costs a small fraction of a cent per run.
"""

from typing import Any

from app.config.settings import Settings
from app.utils.env_setup import (
    EnvWriter, SettingsLoader, SetupReport, TokenPrompt, default_loader, write_env,
)

VerifyCall = Any  # Callable[[str, str], tuple[bool, str]]; kept loose to avoid
                  # importing anthropic's types into a module that must import
                  # cleanly even when the anthropic package is not installed.

_write_env = write_env
_default_loader = default_loader


def verify_openai(api_key: str, model: str) -> tuple[bool, str]:
    """Verify the same structured response path used by live analysis."""
    from app.analysis.ai_analyzer import SYSTEM_PROMPT, _openai_transport, parse_response
    from app.config.settings import AIConfig
    payload = {"candidate": "NO_TRADE", "note": "Connectivity test; no market data supplied."}
    try:
        raw = _openai_transport(SYSTEM_PROMPT, payload,
                                AIConfig(provider="openai", model=model,
                                         openai_api_key=api_key))
        decision = parse_response(raw, payload)
        if not decision.raw_valid or str(decision.decision) != "NO_TRADE":
            return False, "OpenAI returned an invalid verification response."
        return True, f"Verified {model}: valid structured NO_TRADE response."
    except Exception as error:
        return False, f"OpenAI verification failed ({type(error).__name__})."


def default_verify(api_key: str, model: str) -> tuple[bool, str]:
    """One minimal live call proving the key and model actually work.

    Every exception the Anthropic SDK can raise for a bad key, a bad model, a
    network problem or a rate limit is turned into a short, safe message — the
    key itself is never in any exception message this function reads, but the
    surrounding text is still not echoed back verbatim, only classified.
    """
    try:
        import anthropic
    except ImportError:
        return False, ("The anthropic package is not installed. Run: "
                       "python -m pip install anthropic")

    try:
        client = anthropic.Anthropic(api_key=api_key, timeout=20.0)
        response = client.messages.create(
            model=model, max_tokens=8,
            messages=[{"role": "user", "content": "Reply with the single word OK."}],
        )
    except anthropic.AuthenticationError:
        return False, "Anthropic rejected the API key (authentication failed)."
    except anthropic.PermissionDeniedError:
        return False, "The API key does not have permission to use this model."
    except anthropic.NotFoundError:
        return False, f"Model '{model}' was not found or is unavailable to this key."
    except anthropic.RateLimitError:
        return False, ("Rate limited during verification. The key may still be "
                       "valid; wait a moment and try again.")
    except anthropic.APIConnectionError:
        return False, "Could not reach the Anthropic API (network error)."
    except anthropic.APIStatusError as error:
        return False, f"Anthropic returned HTTP {error.status_code}."
    except Exception as error:  # never let setup crash on an SDK surprise
        return False, f"Unexpected error verifying the key ({type(error).__name__})."

    text = "".join(getattr(block, "text", "") for block in response.content
                  if getattr(block, "type", "") == "text").strip()
    return True, f"Verified — {model} replied: {text[:60] or '(empty response)'}"


def run(
    settings: Settings,
    key_prompt: TokenPrompt | None = None,
    env_writer: EnvWriter = write_env,
    loader: SettingsLoader = default_loader,
    verify: VerifyCall | None = None,
) -> SetupReport:
    """Configure the Anthropic provider and verify it with one real call.

    Every exit path — success, an unresolved problem, or a path that does not
    even reach verification — goes through `finish()` at the bottom, so the
    closing summary (what to fix, or how to restart) always appears exactly
    once, regardless of where the function returns from.
    """
    report = SetupReport()
    report.say("AI layer setup")
    report.say("=" * 40)
    ai = settings.ai
    report.say(f"AI_ENABLED:  {ai.enabled}")
    report.say(f"AI_PROVIDER: {ai.provider or 'none'}")
    report.say(f"AI_MODEL:    {ai.model}")

    def finish(final_settings: Settings) -> SetupReport:
        report.settings = final_settings
        report.say()
        if report.problems:
            report.say("Unresolved: " + "; ".join(dict.fromkeys(report.problems)))
            report.say("Fix the items above and run this command again.")
        else:
            report.say("The AI layer is configured and verified.")
            report.say("Restart the live session so it picks up the new configuration:")
            report.say("  New-Item -ItemType File -Force data\\STOP    # then relaunch")
        return report

    if ai.provider == "openai":
        report.say()
        report.say(f"OPENAI_API_KEY: {'SET' if ai.openai_api_key else 'NOT SET'}")
        if not ai.openai_api_key:
            if key_prompt is None:
                report.say("Set OPENAI_API_KEY locally or run setup-ai --token for hidden input.")
                report.fail("OPENAI_API_KEY missing")
                return finish(settings)
            key = (key_prompt("Paste your OpenAI API key (hidden): ") or "").strip()
            if not key:
                report.fail("OPENAI_API_KEY missing")
                return finish(settings)
            try:
                env_writer("OPENAI_API_KEY", key)
                settings = loader()
            except OSError:
                report.fail("could not save OpenAI API key")
                return finish(settings)
        check = verify if verify is not None else verify_openai
        ok, message = check(settings.ai.openai_api_key, settings.ai.model)
        report.say(message)
        if not ok:
            report.fail("OpenAI verification call failed")
        elif not settings.ai.enabled:
            try:
                env_writer("AI_ENABLED", "True")
                settings = loader()
            except OSError:
                report.fail("could not enable AI")
        if ok and not settings.ai.is_active():
            report.fail("AI layer is not active; check environment overrides")
        return finish(settings)

    if ai.provider not in ("anthropic", "none", ""):
        report.say()
        report.say(f"AI_PROVIDER={ai.provider} is not recognised by this command.")
        report.fail(f"unrecognised AI_PROVIDER '{ai.provider}'")
        return finish(settings)

    if ai.provider != "anthropic" and not ai.anthropic_api_key:
        report.say()
        report.say("AI_PROVIDER is not set to anthropic yet. To enable the AI")
        report.say("review layer with Claude, this command will set")
        report.say("AI_PROVIDER=anthropic once a key is entered below.")

    report.say()
    if ai.anthropic_api_key:
        report.say("ANTHROPIC_API_KEY: SET")
    else:
        if key_prompt is None:
            report.say("ANTHROPIC_API_KEY is not set in .env.")
            report.say("Get one at https://console.anthropic.com -> Settings ->")
            report.say("API keys -> Create Key (it starts with sk-ant-). Add")
            report.say("billing credit under Settings -> Billing. Then in your")
            report.say("own terminal run:")
            report.say("  python main.py setup-ai --token")
            report.say("which asks for it with a hidden prompt and never")
            report.say("displays, logs, or echoes it.")
            report.fail("ANTHROPIC_API_KEY missing")
            return finish(settings)

        key = (key_prompt("Paste your Anthropic API key (hidden): ") or "").strip()
        if not key or not key.startswith("sk-ant-"):
            report.say("That does not look like an Anthropic API key (expected")
            report.say("it to start with sk-ant-).")
            report.fail("ANTHROPIC_API_KEY invalid")
            return finish(settings)
        try:
            env_writer("ANTHROPIC_API_KEY", key)
        except OSError:
            report.say("Could not write .env. Check file permissions.")
            report.fail("could not save the Anthropic API key")
            return finish(settings)
        report.say("Key saved to .env (not displayed).")

        if not ai.enabled:
            try:
                env_writer("AI_ENABLED", "True")
                report.say("AI_ENABLED set to True")
            except OSError:
                report.fail("could not set AI_ENABLED")
        if ai.provider != "anthropic":
            try:
                env_writer("AI_PROVIDER", "anthropic")
                report.say("AI_PROVIDER set to anthropic")
            except OSError:
                report.fail("could not set AI_PROVIDER")

        settings = loader()

    report.say()
    report.say(f"Verifying with a minimal live call to {settings.ai.model}...")
    check = verify if verify is not None else default_verify
    ok, message = check(settings.ai.anthropic_api_key, settings.ai.model)
    report.say(message)
    if not ok:
        report.fail("Anthropic verification call failed")

    return finish(settings)
