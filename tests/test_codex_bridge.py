"""29 Oct 2026 Codex bridge: always read-only, ephemeral, no inherited shell environment;
failures never echo the prompt; reviewer and critic refuse folders holding .env.
Fake runner; no Codex call."""
import json
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from research import codex_bridge, codex_critic
from scripts import codex_review


def fake_runner(reply="", returncode=0, seen=None, raises=None):
    def run(cmd, **kwargs):
        if seen is not None:
            seen.append((cmd, kwargs))
        if raises:
            raise raises
        if reply:
            Path(cmd[cmd.index("-o") + 1]).write_text(reply, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, returncode, "", "")
    return run


def test_every_call_is_read_only_ephemeral_and_prompt_goes_on_stdin(tmp_path):
    seen = []
    data = codex_bridge.run_json("SECRET-PROMPT", tmp_path, {"type": "object"}, exe="codex.exe",
                                 runner=fake_runner('noise {"ok": 1} trailing', seen=seen))
    cmd, kwargs = seen[0]
    assert data == {"ok": 1}
    assert cmd[cmd.index("--sandbox") + 1] == "read-only" and "--ephemeral" in cmd
    assert 'shell_environment_policy.inherit="core"' in cmd and "--output-schema" in cmd and cmd[-1] == "-"
    assert "SECRET-PROMPT" not in " ".join(cmd) and kwargs["input"].endswith("SECRET-PROMPT")
    assert kwargs["input"].startswith(codex_bridge.GUARD)


@pytest.mark.parametrize("runner, message", [
    (fake_runner(raises=subprocess.TimeoutExpired("codex", 5)), "timed out"),
    (fake_runner("SECRET-PROMPT", returncode=1), "exited 1"),
    (fake_runner(""), "no final message"),
])
def test_failures_raise_without_echoing_prompt_or_output(tmp_path, runner, message):
    with pytest.raises(codex_bridge.CodexError) as error:
        codex_bridge.run("SECRET-PROMPT", tmp_path, exe="codex.exe", runner=runner)
    assert message in str(error.value) and "SECRET" not in str(error.value)


def test_missing_cli_and_non_json_are_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_bridge, "find_exe", lambda: None)
    with pytest.raises(codex_bridge.CodexError, match="not found"):
        codex_bridge.run("p", tmp_path)
    with pytest.raises(codex_bridge.CodexError, match="not JSON"):
        codex_bridge.run_json("p", tmp_path, {}, exe="codex.exe", runner=fake_runner("plain words"))


def test_reviewer_and_critic_refuse_a_folder_with_env(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text("X=1", encoding="utf-8")
    monkeypatch.setattr(codex_bridge, "run_json", lambda *a, **k: pytest.fail("Codex must not run"))
    assert codex_review.main(["--repo", str(tmp_path), "--base", "a"]) == 3
    assert codex_critic.main(["--name", "x", "--study", "s.py", "--repo", str(tmp_path)]) == 3
    assert capsys.readouterr().out.count("Refused") == 2


def test_review_writes_report_and_maps_verdict_to_exit_code(tmp_path, monkeypatch):
    repo, out = tmp_path / "repo", tmp_path / "out"
    repo.mkdir()
    monkeypatch.setattr(codex_review, "git", lambda r, *a: "app/x.py\n")
    finding = {"severity": "high", "file": "app/x.py", "line": 3, "issue": "crash", "why": "w", "fix": "f"}
    monkeypatch.setattr(codex_bridge, "run_json", lambda prompt, cwd, schema, timeout: (
        {"verdict": "BLOCK", "summary": "s", "findings": [finding]}))
    assert codex_review.main(["--repo", str(repo), "--base", "a", "--out-dir", str(out)]) == 2
    md = next(out.glob("*.md")).read_text(encoding="utf-8")
    assert "**BLOCK**" in md and "`app/x.py:3` crash" in md
    assert json.loads(next(out.glob("*.json")).read_text())["verdict"] == "BLOCK"


def test_critic_writes_report(tmp_path, monkeypatch):
    repo, out = tmp_path / "repo", tmp_path / "out"
    repo.mkdir()
    seen = []
    monkeypatch.setattr(codex_critic, "datetime", type("Clock", (), {"now": staticmethod(
        lambda: datetime(2026, 10, 29, 23, 0, 0))}))
    monkeypatch.setattr(codex_bridge, "run_json", lambda prompt, cwd, schema, timeout: (
        seen.append(prompt) or {"verdict": "MINOR_ISSUES", "summary": "s", "follow_up": ["rerun"],
                                "issues": [{"severity": "medium", "issue": "i", "evidence": "e", "fix": "f"}]}))
    assert codex_critic.main(["--name", "r9", "--study", "research/vrp_study.py", "--repo", str(repo),
                              "--out-dir", str(out)]) == 0
    assert "research/vrp_study.py" in seen[0] and "look-ahead" in seen[0]
    md = next(out.glob("*-r9-*.md")).read_text(encoding="utf-8")
    assert "**MINOR_ISSUES**" in md and "- rerun" in md
    with pytest.raises(FileExistsError):                                    # an earlier audit is never replaced
        codex_critic.main(["--name", "r9", "--study", "s.py", "--repo", str(repo), "--out-dir", str(out)])
