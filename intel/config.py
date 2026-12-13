"""Collector configuration, validated independently of the trading settings.

`app.config.settings` is deliberately NOT imported: a mistake here must never stop
the trading session from starting, and a trading-settings change must never
alter what this service does.
"""

import json
from dataclasses import dataclass, field
from datetime import time as dtime
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = PACKAGE_DIR / "intel_config.json"
ALLOWED_KEYS = {"enabled", "data_dir", "poll_interval_seconds", "quiet_window", "sources",
                "stop_file", "network_pause_window", "trading_status_file", "credentials_env_file"}
SOURCE_KEYS = {"enabled", "interval_seconds", "max_calls_per_day", "min_call_spacing_seconds",
               "stale_after_seconds", "network", "file", "options", "catch_up"}
CATCH_UP_KEYS = {"start", "end", "max_calls", "min_call_spacing_seconds"}


class IntelConfigError(ValueError):
    """The collector configuration is invalid. The trading session is unaffected."""


@dataclass(frozen=True)
class CatchUp:
    """Weekday pre-brief window (owner request 2026-10-18): a labelling source polls every
    cycle while it has pending items, under its own budget, so the 09:00 brief sees
    every overnight headline labelled. Must end before the network pause."""
    start: dtime
    end: dtime
    max_calls: int
    min_call_spacing_seconds: float = 10.0

    def active(self, moment) -> bool:
        clock = moment.timetz().replace(tzinfo=None)
        return moment.weekday() < 5 and self.start <= clock < self.end


@dataclass(frozen=True)
class SourceConfig:
    name: str
    enabled: bool = False
    interval_seconds: int = 3600
    # Network budget, enforced before any request is made (0 = no requests allowed).
    max_calls_per_day: int = 0
    min_call_spacing_seconds: float = 1.0
    stale_after_seconds: int | None = None
    network: bool = False
    file: str | None = None
    options: dict = field(default_factory=dict)     # adapter-specific, validated by the adapter
    catch_up: CatchUp | None = None


@dataclass(frozen=True)
class IntelConfig:
    enabled: bool = False
    data_dir: Path = Path(r"C:\NiftyData\intel")
    poll_interval_seconds: int = 60
    quiet_start: dtime = dtime(9, 29, 30)
    quiet_end: dtime = dtime(9, 31, 0)
    stop_file: str = "STOP"
    sources: dict[str, SourceConfig] = field(default_factory=dict)
    # Wider window around the S3 decision in which NO network request is made
    # (local, file-only sources may still run outside the quiet window).
    network_pause_start: dtime = dtime(9, 25, 0)
    network_pause_end: dtime = dtime(9, 35, 0)
    trading_status_file: Path | None = None        # read-only; pauses polling if trading is unhealthy
    credentials_env_file: Path | None = None       # read at request time; token never stored

    def in_quiet_window(self, moment) -> bool:
        """True from quiet_start to quiet_end inclusive, IST wall clock."""
        clock = moment.timetz().replace(tzinfo=None)
        return self.quiet_start <= clock <= self.quiet_end

    def in_network_pause(self, moment) -> bool:
        clock = moment.timetz().replace(tzinfo=None)
        return self.network_pause_start <= clock <= self.network_pause_end or self.in_quiet_window(moment)


def _bool(value, name):
    if not isinstance(value, bool):
        raise IntelConfigError(f"{name} must be true or false")
    return value


def _int(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise IntelConfigError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _time(value, name):
    try:
        return dtime.fromisoformat(value)
    except (TypeError, ValueError):
        raise IntelConfigError(f"{name} must be HH:MM[:SS]") from None


def parse(document: dict, base: Path = PACKAGE_DIR) -> IntelConfig:
    if not isinstance(document, dict):
        raise IntelConfigError("configuration must be a JSON object")
    unknown = set(document) - ALLOWED_KEYS
    if unknown:
        raise IntelConfigError(f"unknown keys: {sorted(unknown)}")
    quiet = document.get("quiet_window", {"start": "09:29:30", "end": "09:31:00"})
    if not isinstance(quiet, dict) or set(quiet) != {"start", "end"}:
        raise IntelConfigError("quiet_window needs exactly 'start' and 'end'")
    start, end = _time(quiet["start"], "quiet_window.start"), _time(quiet["end"], "quiet_window.end")
    # The S3 decision (09:30:00, 60-second fill window) must always be covered.
    if not (start <= dtime(9, 29, 30) and end >= dtime(9, 31, 0)):
        raise IntelConfigError("quiet_window must cover at least 09:29:30-09:31:00 IST")
    sources = {}
    raw_sources = document.get("sources", {})
    if not isinstance(raw_sources, dict):
        raise IntelConfigError("sources must be an object")
    for name, raw in raw_sources.items():
        if not isinstance(raw, dict) or set(raw) - SOURCE_KEYS:
            raise IntelConfigError(f"source {name}: unknown or invalid keys")
        network = _bool(raw.get("network", False), f"{name}.network")
        calls = _int(raw.get("max_calls_per_day", 0), f"{name}.max_calls_per_day", 0, 2000)
        if network and calls == 0:
            raise IntelConfigError(f"source {name}: network sources need a max_calls_per_day budget")
        spacing = raw.get("min_call_spacing_seconds", 1.0)
        if isinstance(spacing, bool) or not isinstance(spacing, (int, float)) or not 0.5 <= spacing <= 3600:
            raise IntelConfigError(f"{name}.min_call_spacing_seconds must be 0.5-3600")
        stale = raw.get("stale_after_seconds")
        if stale is not None:
            stale = _int(stale, f"{name}.stale_after_seconds", 1, 30 * 86400)
        file = raw.get("file")
        if file is not None:
            if not isinstance(file, str) or not file:
                raise IntelConfigError(f"{name}.file must be a path")
            file = _path(file, base)
        options = raw.get("options", {})
        if not isinstance(options, dict):
            raise IntelConfigError(f"{name}.options must be an object")
        catch_up = _catch_up(raw["catch_up"], name, network) if "catch_up" in raw else None
        sources[name] = SourceConfig(
            name=name, enabled=_bool(raw.get("enabled", False), f"{name}.enabled"),
            interval_seconds=_int(raw.get("interval_seconds", 3600), f"{name}.interval_seconds", 10, 86400),
            max_calls_per_day=calls, min_call_spacing_seconds=float(spacing),
            stale_after_seconds=stale, network=network, file=file, options=options, catch_up=catch_up)
    pause = document.get("network_pause_window", {"start": "09:25:00", "end": "09:35:00"})
    if not isinstance(pause, dict) or set(pause) != {"start", "end"}:
        raise IntelConfigError("network_pause_window needs exactly 'start' and 'end'")
    pause_start = _time(pause["start"], "network_pause_window.start")
    pause_end = _time(pause["end"], "network_pause_window.end")
    if not (pause_start <= start and pause_end >= end):
        raise IntelConfigError("network_pause_window must contain the quiet window")
    for source in sources.values():
        if source.catch_up and source.catch_up.end > pause_start:
            raise IntelConfigError(f"{source.name}.catch_up must end before the network pause")
    optional_paths = {}
    for key in ("trading_status_file", "credentials_env_file"):
        value = document.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            raise IntelConfigError(f"{key} must be a path")
        optional_paths[key] = Path(_path(value, base)) if value else None
    data_dir = document.get("data_dir", r"C:\NiftyData\intel")
    if not isinstance(data_dir, str) or not data_dir:
        raise IntelConfigError("data_dir must be a path")
    stop_file = document.get("stop_file", "STOP")
    if not isinstance(stop_file, str) or "/" in stop_file or "\\" in stop_file or not stop_file:
        raise IntelConfigError("stop_file must be a bare file name")
    return IntelConfig(
        enabled=_bool(document.get("enabled", False), "enabled"),
        data_dir=Path(data_dir),
        poll_interval_seconds=_int(document.get("poll_interval_seconds", 60), "poll_interval_seconds", 5, 3600),
        quiet_start=start, quiet_end=end, stop_file=stop_file, sources=sources,
        network_pause_start=pause_start, network_pause_end=pause_end, **optional_paths)


def _catch_up(raw, name, network) -> CatchUp:
    if not network:
        raise IntelConfigError(f"{name}.catch_up applies to network sources only")
    if not isinstance(raw, dict) or set(raw) - CATCH_UP_KEYS or not {"start", "end", "max_calls"} <= set(raw):
        raise IntelConfigError(f"{name}.catch_up needs start, end and max_calls")
    start, end = _time(raw["start"], f"{name}.catch_up.start"), _time(raw["end"], f"{name}.catch_up.end")
    if not start < end:
        raise IntelConfigError(f"{name}.catch_up.start must be before end")
    spacing = raw.get("min_call_spacing_seconds", 10.0)
    if isinstance(spacing, bool) or not isinstance(spacing, (int, float)) or not 5 <= spacing <= 3600:
        raise IntelConfigError(f"{name}.catch_up.min_call_spacing_seconds must be 5-3600")
    return CatchUp(start, end, _int(raw["max_calls"], f"{name}.catch_up.max_calls", 1, 500), float(spacing))


def _path(value: str, base: Path) -> str:
    return str((base / value).resolve()) if not Path(value).is_absolute() else value


def load_config(path: Path | None = None) -> IntelConfig:
    target = Path(path) if path else DEFAULT_CONFIG
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise IntelConfigError(f"configuration not found: {target}") from None
    except ValueError:
        raise IntelConfigError("configuration is not valid JSON") from None
    return parse(document, target.parent)
