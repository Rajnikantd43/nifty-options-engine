"""Codex research critic (29 Oct 2026): a read-only statistical audit of a study before
its conclusion is recorded. Report only: it never reruns a study, never reads or
changes protected evidence on anyone's behalf, and its verdict does not change a result.

    python -m research.codex_critic --name r9 --study research/vrp_study.py \
        --context C:/NiftyData/history/reports/round9_vrp.txt [--question "..."]

Writes research/reports/codex_critic/<day>-<name>-<time>.{json,md}, never overwriting.
Exit 0 when written, 3 if not.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research import codex_bridge  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "research" / "reports" / "codex_critic"
REPO = Path("C:/NiftyData/worktrees/p0-position-safety")      # same code, no .env
CHECKS = """Check, with evidence from the code and reports:
- look-ahead: any feature, threshold or exit that uses information after the decision time
- leakage: out-of-sample data influencing in-sample choices; parameters picked after seeing results
- selection and missing data: unpriced or skipped entries that are not missing at random
- multiple testing: number of variants/attempts versus the significance gate actually used
- costs and fills: spread, charges, stale prints, fills a real trader could not get
- sample: effective sample size (day clustering, overlapping trades), regime concentration
- whether the stated conclusion follows from the numbers"""

SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["verdict", "summary", "issues", "follow_up"],
          "properties": {
              "verdict": {"type": "string", "enum": ["SOUND", "MINOR_ISSUES", "FLAWED"]},
              "summary": {"type": "string"},
              "issues": {"type": "array", "items": {
                  "type": "object", "additionalProperties": False,
                  "required": ["severity", "issue", "evidence", "fix"],
                  "properties": {"severity": {"type": "string", "enum": ["high", "medium", "low"]},
                                 "issue": {"type": "string"}, "evidence": {"type": "string"},
                                 "fix": {"type": "string"}}}},
              "follow_up": {"type": "array", "items": {"type": "string"}}}}


def prompt(studies, contexts, question):
    return ("You are the statistical auditor of a NIFTY options research lab (paper trading only). "
            "Audit this study. Read the code and reports; you may run read-only commands to inspect "
            "them, but never rerun the study or open credential files.\n"
            f"Study code: {', '.join(studies)}\n"
            f"Reports and notes: {', '.join(contexts) or 'none'}\n"
            f"{('Question from the lab: ' + question) if question else ''}\n\n{CHECKS}\n\n"
            "verdict FLAWED if a problem could reverse the conclusion; MINOR_ISSUES if it changes "
            "confidence but not the conclusion; SOUND otherwise. Be specific; no generic advice.")


def markdown(name, result, studies, contexts):
    lines = [f"# Codex critique: {name}", "", f"Verdict: **{result['verdict']}**", "", result["summary"], "",
             f"Study: {', '.join(studies)}", f"Context: {', '.join(contexts) or 'none'}", "", "## Issues"]
    for i in result["issues"]:
        lines += [f"- **{i['severity'].upper()}** {i['issue']}", f"  - evidence: {i['evidence']}",
                  f"  - fix: {i['fix']}"]
    if not result["issues"]:
        lines.append("None.")
    lines += ["", "## Follow-up"] + [f"- {f}" for f in result["follow_up"] or ["None."]]
    lines += ["", "_Advisory critique; results stand as recorded until a pre-registered rerun says otherwise._"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--study", action="append", required=True)
    parser.add_argument("--context", action="append", default=[])
    parser.add_argument("--question", default="")
    parser.add_argument("--repo", default=str(REPO))
    parser.add_argument("--out-dir", default=str(OUT))
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    if (repo / ".env").exists():
        print("Refused: critic repo contains .env; use a worktree without credentials")
        return 3
    try:
        result = codex_bridge.run_json(prompt(args.study, args.context, args.question), repo, SCHEMA,
                                       timeout=args.timeout)
    except codex_bridge.CodexError as error:
        print(f"Codex critique failed: {error}")
        return 3
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now():%Y-%m-%d}-{args.name}-{datetime.now():%H%M%S}"
    with (out / f"{stem}.json").open("x", encoding="utf-8") as handle:     # never overwrite an audit
        handle.write(json.dumps(result, indent=1))
    with (out / f"{stem}.md").open("x", encoding="utf-8") as handle:
        handle.write(markdown(args.name, result, args.study, args.context))
    print(f"Codex critique {args.name}: {result['verdict']} ({len(result['issues'])} issues) -> {out / stem}.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
