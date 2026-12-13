"""Shared research guards: fingerprints, run manifests, freshness, OOS gate.

Implements the Codex reviews of 2026-10-09 (docs/STRATEGY_LAB.md section 6):

* every run has a unique ID and a manifest of its effective settings, cost
  model, window, acceptance rule, source hashes and input-data hash;
* an in-sample PASS is stored with the run FINGERPRINT that earned it. OOS is
  only allowed when the fingerprint computed now is identical, so a PASS cannot
  survive a change to code, settings, data, split, costs or acceptance rule;
* an option print older than QUOTE_MAX_AGE_MINUTES is not a fill.
"""

import hashlib
import json
import sys
from dataclasses import asdict, is_dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from research.download_history import HISTORY_DIR

ROOT = Path(__file__).resolve().parents[1]
# Pre-registered 2026-10-09: two 5-minute bars. Older prints are not executable.
# A 10-minute-old print is still a MODELLED fill, not a guaranteed quote.
QUOTE_MAX_AGE_MINUTES = 10
FEE_SCENARIO = ("constant-fee scenario: today's configured brokerage, STT, exchange, "
                "SEBI, stamp and GST rates applied to every historical date; not the "
                "fees in force on those dates")
ASSESSMENTS = HISTORY_DIR / "assessments"
MANIFESTS = HISTORY_DIR / "manifests"
SOURCES = ("research/*.py", "app/positions/charges.py", "app/engine/analysis_engine.py",
           "app/analysis/*.py", "app/risk/risk_engine.py", "app/positions/*.py",
           "app/options/*.py", "app/indicators/*.py", "app/config/settings.py",
           "app/market_data/models.py")


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _plain(value):
    if is_dataclass(value):
        return {k: _plain(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def source_hashes() -> dict[str, str]:
    files = sorted({p for pattern in SOURCES for p in ROOT.glob(pattern) if p.is_file()})
    return {str(p.relative_to(ROOT)).replace("\\", "/"): _sha_bytes(p.read_bytes()) for p in files}


@lru_cache(maxsize=1)
def data_hash() -> str:
    """Content hash of every downloaded input file (index candles, option candles,
    contract metadata, expiry list). Computed once per process."""
    digest = hashlib.sha256()
    for folder in ("index", "options"):
        base = HISTORY_DIR / folder
        if not base.exists():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file() and p.suffix in (".csv", ".json")):
            digest.update(str(path.relative_to(HISTORY_DIR)).replace("\\", "/").encode())
            digest.update(_sha_bytes(path.read_bytes()).encode())
    return digest.hexdigest()


def settings_snapshot(settings) -> dict:
    if settings is None:
        return {}
    return {name: _plain(getattr(settings, name)) for name in ("strategy", "risk", "instruments")}


def fingerprint(stage: str, strategy: str, settings=None, window=None,
                rule: str = "", extra: dict | None = None) -> str:
    """Identity of a tested configuration. Any change yields a new fingerprint."""
    document = {"stage": stage, "strategy": strategy, "settings": settings_snapshot(settings),
                "window": _plain(window), "rule": rule, "extra": _plain(extra or {}),
                "quote_max_age": QUOTE_MAX_AGE_MINUTES, "fees": FEE_SCENARIO,
                "sources": source_hashes(), "data": data_hash()}
    return _sha_bytes(json.dumps(document, sort_keys=True, default=str).encode())


def write_manifest(run: str, settings=None, extra: dict | None = None,
                   fingerprints: dict | None = None, outputs: list | None = None) -> str:
    """Persist what a run used under a unique run ID; returns the run ID."""
    created = datetime.now()
    from uuid import uuid4
    run_id = f"{run}-{created:%Y%m%dT%H%M%S%f}-{uuid4().hex}"
    document = {"run_id": run_id, "run": run, "created": created.isoformat(timespec="seconds"),
                "argv": sys.argv, "quote_max_age_minutes": QUOTE_MAX_AGE_MINUTES,
                "fee_scenario": FEE_SCENARIO, "sources": source_hashes(),
                "data_hash": data_hash(), "settings": settings_snapshot(settings),
                "fingerprints": fingerprints or {}, "outputs": [str(p) for p in (outputs or [])],
                "extra": _plain(extra or {})}
    MANIFESTS.mkdir(parents=True, exist_ok=True)
    (MANIFESTS / f"{run_id}.json").write_text(json.dumps(document, indent=1, default=str),
                                              encoding="utf-8")
    return run_id


def record_assessment(stage: str, results: dict[str, bool], fingerprints: dict[str, str],
                      run_id: str, details: dict | None = None) -> None:
    """Persist IS verdicts, each bound to the fingerprint that earned it."""
    ASSESSMENTS.mkdir(parents=True, exist_ok=True)
    path = ASSESSMENTS / f"{stage}.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    entries = previous.get("entries", {})
    for strategy, passed in results.items():
        entries[strategy] = {"passed": bool(passed), "fingerprint": fingerprints[strategy],
                             "run_id": run_id,
                             "recorded": datetime.now().isoformat(timespec="seconds")}
    path.write_text(json.dumps({"stage": stage, "entries": entries,
                                "details": _plain(details or {})}, indent=1), encoding="utf-8")


def oos_allowed(stage: str, strategy: str, current_fingerprint: str) -> bool:
    """True only for a recorded PASS whose fingerprint equals the current one."""
    path = ASSESSMENTS / f"{stage}.json"
    if not path.exists():
        return False
    entry = json.loads(path.read_text(encoding="utf-8")).get("entries", {}).get(strategy)
    return bool(entry and entry.get("passed") and entry.get("fingerprint") == current_fingerprint)
