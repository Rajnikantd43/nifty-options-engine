"""Every Market Evidence threshold in one frozen place (documented in docs/STRATEGY_LAB.md).

Defaults are research starting points chosen BEFORE any evaluation, not fitted
values. An optional JSON file (MARKET_EVIDENCE_CONFIG) may override them; unknown
keys or wrong types are rejected rather than ignored. The values in force are
fingerprinted into every record so a later change cannot be mixed silently.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path


@dataclass(frozen=True)
class EvidenceThresholds:
    # Structure
    opening_range_minutes: int = 15            # first 3 five-minute bars
    ema_fast: int = 20
    ema_slow: int = 50
    ema_slope_bars: int = 3                    # slope = (EMA_t - EMA_t-k) / k, points per bar
    efficiency_bars: int = 12                  # ER over the last 12 completed bars of TODAY
    atr_bars: int = 14                         # simple mean of true range (deterministic)
    range_median_bars: int = 20
    rv_short_bars: int = 12                    # 1 hour
    rv_medium_bars: int = 75                   # about one session
    bars_per_year: int = 18_900                # 75 bars x 252 sessions, to annualise RV (percent)
    trend_er_min: float = 0.50                 # TRENDING needs ER >= this AND EMA alignment
    range_er_max: float = 0.25                 # RANGING when ER <= this
    # Levels, sweeps, acceptance
    swing_strength: int = 2                    # fractal: 2 completed bars each side
    level_buffer_points: float = 3.0
    level_buffer_atr: float = 0.10             # buffer = max(points, atr * ATR)
    accept_confirm_bars: int = 1               # completed bars that must NOT close back inside
    reject_within_bars: int = 2                # close back through within this many bars = rejection
    sweep_min_atr: float = 0.05                # rejection with an excursion >= this = sweep
    approach_atr: float = 0.30                 # |close - level| <= this * ATR = APPROACH
    event_memory_bars: int = 6                 # an event is reported for 30 minutes
    # FVG / IFVG
    fvg_min_points: float = 2.0
    fvg_min_atr: float = 0.10
    fvg_violation_buffer_points: float = 0.0
    # Futures participation
    rvol_lookback_sessions: int = 20
    rvol_min_sessions: int = 5
    rvol_high: float = 1.5
    futures_flat_points: float = 1.0
    futures_stale_seconds: int = 60
    futures_min_frames: int = 30               # fewer frames in a bar = MISSING (feed gap)
    futures_max_gap_seconds: int = 20          # longest frame-free stretch incl. bar edges; more = MISSING
    # Order flow (approximate aggressor side from feed snapshots)
    depth_levels: int = 5
    imbalance_min: float = 0.10                # |delta/volume| below this = BALANCED
    effective_move_atr: float = 0.15           # pressure that moved price >= this * ATR = EFFECTIVE
    replenish_min_volume: int = 650            # 10 lots of 65
    # Volatility
    vol_low_percentile: float = 20.0
    vol_high_percentile: float = 80.0
    vol_expanding_ratio: float = 1.5           # RV short / RV medium
    vol_compressing_ratio: float = 0.67
    vix_change_tolerance_seconds: int = 120
    iv_change_max_age_seconds: int = 900
    skew_offset_points: int = 200
    # Options context
    nearby_strikes: int = 2
    option_volume_min_sessions: int = 5
    option_volume_lookback_sessions: int = 20
    option_volume_high: float = 2.0
    option_delta_max_age_seconds: int = 900
    # Scoring (research only)
    order_flow_weight: float = 0.5             # approximate aggressor side counts half
    support_margin: float = 1.0
    conflict_high: float = 0.5
    min_data_quality: float = 0.5

    def fingerprint(self) -> str:
        blob = json.dumps(asdict(self), sort_keys=True).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()[:16]


def load(path: str | Path | None) -> EvidenceThresholds:
    defaults = EvidenceThresholds()
    if not path:
        return defaults
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("market evidence config must be a JSON object")
    types = {f.name: type(getattr(defaults, f.name)) for f in fields(defaults)}
    unknown = sorted(set(data) - set(types))
    if unknown:
        raise ValueError(f"unknown market evidence thresholds: {', '.join(unknown)}")
    for key, value in data.items():
        expected = types[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (expected is int and not isinstance(value, int)):
            raise ValueError(f"market evidence threshold {key} must be {expected.__name__}")
    return replace(defaults, **{k: types[k](v) for k, v in data.items()})
