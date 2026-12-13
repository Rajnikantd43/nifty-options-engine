"""Read-only bridge to the Codex CLI (29 Oct 2026).

Codex (OpenAI, signed in through the owner's ChatGPT account) is a second AI used as a
strategy inventor, release reviewer and research critic. Every call runs with the
read-only sandbox, an ephemeral session and a minimal shell environment (no inherited
variables, so no credentials reach the model's commands); only its final message is
used. It never writes files, places orders or changes the engine.

    from research import codex_bridge
    data = codex_bridge.run_json(prompt, cwd, schema)
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

GUARD = ("Rules: you are read-only. Never open .env files, tokens or credential stores, never print "
         "secrets, never modify files, never contact brokers or place orders.")


class CodexError(RuntimeError):
    pass


def find_exe():
    """CODEX_EXE, else the newest desktop-app CLI, else `codex` on PATH; None if absent."""
    explicit = os.environ.get("CODEX_EXE")
    if explicit and Path(explicit).is_file():
        return explicit
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
    found = sorted(base.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True) if base.is_dir() else []
    return str(found[0]) if found else shutil.which("codex")


def command(exe, cwd, out, schema_path=None):
    cmd = [exe, "exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check", "--color", "never",
           "-c", 'shell_environment_policy.inherit="core"', "-C", str(cwd), "-o", str(out)]
    if schema_path is not None:
        cmd += ["--output-schema", str(schema_path)]
    return cmd + ["-"]                                   # prompt on stdin, never on the command line


def run(prompt, cwd, schema=None, timeout=600, exe=None, runner=subprocess.run):
    """Codex's final message as text. Raises CodexError without echoing the prompt or output."""
    exe = exe or find_exe()
    if not exe:
        raise CodexError("codex CLI not found")
    with tempfile.TemporaryDirectory(prefix="codex_") as tmp:
        out, schema_path = Path(tmp) / "last.txt", None
        if schema is not None:
            schema_path = Path(tmp) / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
        try:
            done = runner(command(exe, cwd, out, schema_path), input=f"{GUARD}\n\n{prompt}", capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise CodexError(f"codex timed out after {timeout}s") from None
        if done.returncode != 0:
            raise CodexError(f"codex exited {done.returncode}")
        text = out.read_text(encoding="utf-8").strip() if out.exists() else ""
    if not text:
        raise CodexError("codex returned no final message")
    return text


def run_json(prompt, cwd, schema, timeout=600, exe=None, runner=subprocess.run):
    text = run(prompt, cwd, schema, timeout, exe, runner)
    try:
        return json.loads(text[text.find("{"):text.rfind("}") + 1])
    except ValueError:
        raise CodexError("codex final message was not JSON") from None
