"""Pytest audit-only artifact relocation; never alters the engine or test assertions.

The existing long drill writes a fixed evidence path. Redirect that ONE write to
a new audit artifact so rerunning it cannot replace earlier research evidence.
"""
from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def preserve_previous_drill(request, monkeypatch):
    if request.node.name != "test_real_120_second_io_failure_drill":
        return
    root = Path(__file__).resolve().parents[1]
    old = root / "data/research/oct21_incident_remediation/failure-drill.json"
    new = root / "data/research/post_recovery_audit_2026-10-22/independent-120s-drill.json"
    original = Path.write_text
    def write(path, data, *args, **kwargs):
        if path.resolve() == old.resolve():
            if new.exists():
                raise RuntimeError("Audit drill evidence already exists; preserve it")
            path = new
        return original(path, data, *args, **kwargs)
    monkeypatch.setattr(Path, "write_text", write)
