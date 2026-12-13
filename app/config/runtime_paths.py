"""Where the live runtime writes (24 Oct 2026, local runtime migration).

The engine's hot files (day journals, alert outbox, safety marker, locks, status)
live under DATA_DIR and its logs under LOG_DIR. Both may point to a local NTFS
folder outside OneDrive, e.g. C:\\NiftyData\\runtime\\data. Research evidence
stays in <project>/data/research (RESEARCH_DIR=data/research), because the
frozen VX1 writer hard-codes that path. When DATA_DIR moves, <project>/data
becomes a post-session mirror of the runtime folder (scripts/runtime_mirror.py),
so post-session and frozen readers that use <project>/data/<day> keep working.

These helpers resolve the three folders exactly as Settings does (same .env,
same precedence, same StorageConfig rules) without loading or validating the
rest of the settings, so lightweight scripts can use them.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

from app.config.settings import PROJECT_ROOT, StorageConfig

LEGACY_DATA = PROJECT_ROOT / "data"
FROZEN_RESEARCH = LEGACY_DATA / "research"     # research/decision/vx1_forward.py OUT_DIR


def storage(env_file: Path | None = None, environ=None) -> StorageConfig:
    path = PROJECT_ROOT / ".env" if env_file is None else env_file
    values = dict(dotenv_values(path, interpolate=False)) if path.is_file() else {}
    values.update(os.environ if environ is None else environ)

    def get(key, default):
        raw = values.get(key)
        return default if raw is None else (str(raw).strip() or default)
    return StorageConfig(data_dir=get("DATA_DIR", "data"), log_dir=get("LOG_DIR", "logs"),
                         research_dir=get("RESEARCH_DIR", ""))


def data_root() -> Path:
    return storage().data_path()


def log_root() -> Path:
    return storage().log_path()


def research_root() -> Path:
    return storage().research_path()


def mirrored(config: StorageConfig) -> bool:
    """True when the runtime lives outside <project>/data (which is then a mirror)."""
    return _same(config.data_path(), LEGACY_DATA) is False


def _same(a: Path, b: Path):
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return None


def _onedrive(path: Path) -> bool:
    roots = [os.environ.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
    text = str(path.resolve()).lower()
    return any(r and text.startswith(str(Path(r).resolve()).lower()) for r in roots) or "\\onedrive\\" in text


def check(config: StorageConfig) -> dict:
    """Configuration problems (block a start) and warnings (report only)."""
    problems, warnings = [], []
    if not _same(config.research_path(), FROZEN_RESEARCH):
        problems.append("RESEARCH_DIR_NOT_FROZEN_LOCATION: research must stay in <project>/data/research "
                        "(the frozen VX1 writer uses it); set RESEARCH_DIR=data/research")
    if _onedrive(config.data_path()):
        warnings.append("DATA_DIR_ON_ONEDRIVE")
    if _onedrive(config.log_path()):
        warnings.append("LOG_DIR_ON_ONEDRIVE")
    return {"data": str(config.data_path()), "logs": str(config.log_path()),
            "research": str(config.research_path()), "mirrored": mirrored(config),
            "problems": problems, "warnings": warnings}
