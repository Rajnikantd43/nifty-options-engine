"""Frozen S3 / S3-LTP protection.

The forward test is only meaningful if its code does not drift. These tests fail
on ANY byte change to app/strategies/s3_gap_fill.py unless a new approved entry
(with a human approval reference) is added to tests/frozen_s3_baseline.json —
and a version-string bump on its own can never satisfy them. They also prove the
intelligence package cannot reach or alter S3.
"""

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
S3_FILE = ROOT / "app" / "strategies" / "s3_gap_fill.py"
BASELINE = json.loads((ROOT / "tests" / "frozen_s3_baseline.json").read_text(encoding="utf-8"))


def current_sha():
    return hashlib.sha256(S3_FILE.read_bytes()).hexdigest()


def approved_entry():
    entries = [e for e in BASELINE["approved"] if e["sha256"] == current_sha()]
    return entries[-1] if entries else None


def test_every_approval_names_a_human_approval():
    for entry in BASELINE["approved"]:
        assert entry["approved_by"].strip() and entry["approval_reference"].strip()
        assert len(entry["sha256"]) == 64 and entry["approved_at"]


def test_s3_file_matches_an_approved_baseline():
    assert approved_entry() is not None, (
        "app/strategies/s3_gap_fill.py changed without approval. The S3/S3-LTP forward test "
        "is frozen: revert the change, or obtain explicit owner approval and add a new entry "
        "to tests/frozen_s3_baseline.json (a version bump alone does not authorize it).")


def test_versions_match_the_approved_entry():
    """A changed version string with unchanged code, or the reverse, is refused."""
    from app.strategies import s3_gap_fill as s3
    entry = approved_entry()
    assert entry is not None
    assert s3.RULES_VERSION == entry["rules_version"]
    assert s3.EXECUTION_PROTOCOL == entry["execution_protocol"]
    assert s3.VARIANTS["S3-LTP"]["rules"] == entry["s3ltp_rules_version"]


def test_a_version_bump_alone_cannot_authorize_a_change(tmp_path):
    """Simulate an edit that bumps RULES_VERSION: its hash is not approved."""
    edited = S3_FILE.read_text(encoding="utf-8").replace(
        BASELINE["approved"][-1]["rules_version"], "S3-round3-VBUY-2099-01-01")
    digest = hashlib.sha256(edited.encode("utf-8")).hexdigest()
    assert digest not in {e["sha256"] for e in BASELINE["approved"]}


def test_existing_parity_test_still_reproduces_research_s3():
    """Integration: the frozen rules still reproduce every research S3 trade."""
    from tests import test_s3_forward
    if not (test_s3_forward.HISTORY / "screens" / "S3.csv").exists():
        pytest.skip("research history absent on this machine")
    test_s3_forward.test_live_rules_reproduce_every_research_s3_trade()


# ------------------------------------------------ intel cannot touch S3

FORBIDDEN_PREFIXES = ("app.strategies", "app.engine", "app.analysis", "app.risk",
                      "app.positions", "app.options", "app.broker", "app.market_data",
                      "app.alerts", "app.config", "app.storage", "openai", "anthropic",
                      "websocket", "websockets", "upstox_client")


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def test_intel_source_never_imports_trading_or_llm_modules():
    files = list((ROOT / "intel").rglob("*.py")) + [ROOT / "scripts" / "intel_session.py",
                                                     ROOT / "scripts" / "intel_validate_live.py"]
    offenders = [(f.name, m) for f in files for m in _imports(f)
                 if m.startswith(FORBIDDEN_PREFIXES)]
    assert offenders == []


def test_running_the_collector_loads_no_trading_module(tmp_path):
    """In a fresh interpreter: run one collector pass, then inspect sys.modules."""
    code = f"""
import sys, json
sys.path.insert(0, {str(ROOT)!r})
from datetime import datetime
from dataclasses import replace
from app.utils.time_utils import IST
from intel.config import load_config
from intel.collector import Collector, build_sources
cfg = replace(load_config(), data_dir=__import__('pathlib').Path({str(tmp_path)!r}), enabled=True)
c = Collector(cfg, build_sources(cfg), clock=lambda: datetime(2026, 10, 10, 12, 0, tzinfo=IST),
              sleeper=lambda s: None)
assert c.run(max_cycles=1) == 0
# Phase 2: load every adapter and the features layer as well.
import intel.features, intel.health, intel.upstox_read
import intel.sources.global_indices, intel.sources.mcx_crude, intel.sources.news_upstox
import intel.sources.masters, intel.sources.blocked
# Phase 3: holidays, schema checks, quality report.
import intel.sessions, intel.schema_check, intel.quality
print(json.dumps(sorted(m for m in sys.modules
                        if m.startswith(('app', 'openai', 'anthropic', 'websocket', 'requests')))))
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    assert set(loaded) <= {"app", "app.utils", "app.utils.time_utils", "app.utils.session_lock"}


def test_s3_decisions_are_identical_with_intel_loaded():
    """Importing and exercising intel changes nothing S3 computes."""
    from tests.test_s3_forward import DAY, history
    from app.strategies import s3_gap_fill as s3
    def decision():
        candles = history()
        today = s3.session_bars(candles, DAY)
        return s3.decide(today, s3.previous_close(candles, DAY), 20.0)
    before = decision()
    import intel.collector, intel.sources.calendar, intel.store  # noqa: F401
    assert decision() == before
    assert current_sha() == approved_entry()["sha256"]
