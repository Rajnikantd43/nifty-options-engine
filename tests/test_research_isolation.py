"""P3 (2026-10-21): registered forward evaluations stay isolated from operational code.

Static checks over the repository's own code. They prove that no automated path reads
interim outcomes; they cannot stop a person with file access from opening the files."""

import ast
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTCOME_ARTIFACTS = ("bindings.jsonl", "verdict.json", "release.json", "access_ledger.jsonl", "scores.jsonl")
VX1_OUTCOME_FUNCTIONS = {"evaluate", "_outcome", "_valid_bindings", "outcome_snapshot", "official_closes"}


def python_files():
    for base in ("app", "scripts", "intel", "research"):
        yield from (ROOT / base).rglob("*.py")


def test_only_the_vx1_module_names_its_outcome_artifacts():
    owner = ROOT / "research" / "decision" / "vx1_forward.py"
    offenders = []
    for path in python_files():
        if path == owner:
            continue
        text = path.read_text(encoding="utf-8-sig")
        if "vx1_forward" in text and any(a in text for a in OUTCOME_ARTIFACTS):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_operational_code_calls_only_the_vx1_logging_step():
    """The watcher may call vx1_forward.step and run the --score CLI (binding only);
    nothing operational calls the outcome or evaluation functions."""
    for path in python_files():
        if path.parts[-3:-1] == ("research", "decision") and path.name == "vx1_forward.py":
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", (DeprecationWarning, SyntaxWarning))   # other files' escapes
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id in ("vx1_forward", "vf")):
                assert node.attr not in VX1_OUTCOME_FUNCTIONS, f"{path}: vx1_forward.{node.attr}"


def test_brief_and_dashboard_publish_no_outcome_statistics(tmp_path):
    from app.reports import morning_brief as mb
    assert set(mb.track_record(tmp_path / "none.csv")) == {"recorded", "required", "blind"}
    dashboard = (ROOT / "scripts" / "agent_dashboard.py").read_text(encoding="utf-8")
    assert "vx1_forward/" not in dashboard and "ledger.csv" not in dashboard   # no path to either store
