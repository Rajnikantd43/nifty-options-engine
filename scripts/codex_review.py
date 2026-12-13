"""Codex release review (29 Oct 2026): an independent, read-only second opinion on a
release diff before deploy. Advisory: it never edits, never deploys and never blocks
release_stabilization.py by itself; findings are read and judged by the release owner.

    python scripts/codex_review.py --repo C:/NiftyData/worktrees/p0-position-safety --base efe2966 [--head HEAD]

Exit code: 0 PASS, 1 CONCERNS, 2 BLOCK, 3 review could not run.
Writes <out-dir>/codex-review-<base>-<head>-<time>.{json,md}.
"""

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research import codex_bridge  # noqa: E402

OUT = Path("C:/NiftyData/reviews")
FROZEN = ("app/replay/recorded_inputs.py", "app/replay/replay_engine.py", "app/storage/csv_store.py",
          "app/utils/evidence_guard.py", "research/decision/option_execution.py", "research/decision/snapshot.py",
          "research/decision/vx1_forward.py", "research/download_history.py")
RULES = f"""Project safety rules the change must keep:
- Paper trading only: no real broker orders, no live execution path, no Upstox Market Feed V2.
- No credentials in code, logs, reports or tool output; .env is never committed.
- NIFTY expiry is never hard-coded; option data is never fabricated; no signals from stale data.
- AI never overrides hard risk controls; AI_REQUIRED stays enabled.
- These frozen files must not change: {', '.join(FROZEN)}.
- Protected history under C:/NiftyData/history is write-once: existing files are never replaced.
- Research code must not leak out-of-sample results into in-sample choices.
- Windows: file replaces need retry on PermissionError; long-running services must not crash on I/O errors."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "summary", "findings"],
          "properties": {
              "verdict": {"type": "string", "enum": ["PASS", "CONCERNS", "BLOCK"]},
              "summary": {"type": "string"},
              "findings": {"type": "array", "items": {
                  "type": "object", "additionalProperties": False,
                  "required": ["severity", "file", "line", "issue", "why", "fix"],
                  "properties": {"severity": {"type": "string", "enum": ["high", "medium", "low"]},
                                 "file": {"type": "string"}, "line": {"type": "integer"},
                                 "issue": {"type": "string"}, "why": {"type": "string"},
                                 "fix": {"type": "string"}}}}}}
EXIT = {"PASS": 0, "CONCERNS": 1, "BLOCK": 2}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def prompt(base, head, files):
    return (f"You are the independent release reviewer for a NIFTY options PAPER-trading platform.\n"
            f"Review the change `git diff {base}..{head}` in this repository (run git commands to read it "
            f"and open surrounding code as needed). Changed files:\n{files}\n\n{RULES}\n\n"
            "Report only real problems: bugs, crashes, data loss, safety-rule breaks, look-ahead or "
            "leakage in research, missing error handling on service paths. No style nits. "
            "verdict BLOCK only for a high-severity problem that must be fixed before deploy; "
            "CONCERNS for anything else worth fixing; PASS when nothing material was found. "
            "Use line 0 when a finding has no single line.")


def markdown(result, base, head, files):
    lines = [f"# Codex release review {base}..{head}", "", f"Verdict: **{result['verdict']}**", "",
             result["summary"], "", f"Files: {len(files.splitlines())}", ""]
    for f in result["findings"]:
        lines += [f"- **{f['severity'].upper()}** `{f['file']}:{f['line']}` {f['issue']}",
                  f"  - why: {f['why']}", f"  - fix: {f['fix']}"]
    if not result["findings"]:
        lines.append("No findings.")
    lines += ["", "_Advisory second opinion; the release owner decides._"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--out-dir", default=str(OUT))
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    if (repo / ".env").exists():
        print("Refused: review repo contains .env; review a worktree without credentials")
        return 3
    try:
        files = git(repo, "diff", "--name-only", f"{args.base}..{args.head}").strip()
        if not files:
            print("Nothing to review: empty diff")
            return 0
        result = codex_bridge.run_json(prompt(args.base, args.head, files), repo, SCHEMA, timeout=args.timeout)
    except (subprocess.CalledProcessError, codex_bridge.CodexError) as error:
        print(f"Codex review failed: {type(error).__name__}: {error}")
        return 3
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"codex-review-{args.base}-{args.head}-{datetime.now():%Y%m%dT%H%M%S}".replace("/", "_")
    (out / f"{stem}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    (out / f"{stem}.md").write_text(markdown(result, args.base, args.head, files), encoding="utf-8")
    high = sum(f["severity"] == "high" for f in result["findings"])
    print(f"Codex review: {result['verdict']} ({len(result['findings'])} findings, {high} high) -> {out / stem}.md")
    return EXIT.get(result["verdict"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
