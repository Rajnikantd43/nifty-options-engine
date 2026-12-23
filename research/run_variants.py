"""Run the pre-registered variant set, one full backtest each.

The list is fixed BEFORE looking at full-period results, each entry tied to a
Phase 2 finding or a rule added recently, so the search cannot quietly expand
until something looks good by chance.

    python -m research.run_variants [name ...]
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

VARIANTS = {
    "baseline": [],
    # Phase 2D: extended moves kept going; does the anti-chase rule cost money?
    "no_chase": ["max_expected_move_used=0"],
    # Phase 2A: high VIX rank days were the *least* overpriced.
    "no_ivrank": ["iv_rank_max_percentile=0"],
    "no_premium_confirm": ["premium_confirm_min_ratio=0"],
    # Expiry handling: same-day allowed, and skipping 1-day-to-expiry too.
    "expiry_day_ok": ["min_days_to_expiry=0"],
    "dte2": ["min_days_to_expiry=2"],
    # Reward/risk threshold, both directions.
    "rr12": ["min_reward_risk=1.2"],
    "rr20": ["min_reward_risk=2.0"],
    "no_grace": ["soft_exit_min_hold_minutes=0"],
    "score6": ["signal_min_score=6"],
    # Stop and target geometry.
    "stop15": ["stop_atr_multiple=1.5"],
    "target25": ["target1_atr_multiple=2.5"],
    # POST-HOC, added after the in-sample baseline showed 36% of trades stopped
    # out within minutes and a median hold of 10 minutes. Judged on OOS like
    # everything else; flagged so the report can say they were not pre-registered.
    "posthoc_hold120": ["soft_exit_min_hold_minutes=120"],
    "posthoc_one_trade": ["max_trades_per_day=1"],
    "posthoc_open_only": ["new_entry_cutoff_time=10:30"],
    # POST-HOC, registered 2026-10-13 after live what-ifs (8-13 Oct) showed setups
    # blocked by the room and chase filters out-earning taken trades. Removes both
    # filters only; every risk cap, cutoff and loss limit is unchanged.
    "posthoc_no_room_chase": ["room_filter=off", "max_expected_move_used=0"],
    # POST-HOC, registered 2026-11-03 before any result, after the 30 Oct / 2 Nov
    # up-moves: (a) a fresh baseline on today's engine; (b) room checked only
    # against price-structure levels (round numbers / OI levels ignored); (c) half
    # the room requirement; (d) no loss cooldown and no consecutive-loss stop.
    # Same IS window and gate; OOS only after an IS PASS.
    "baseline_nov03": [],
    "posthoc_room_structural": ["room_filter=structural"],
    # (breakout clearance cannot go below 0.5 ATR: settings validation; set 3 Nov before any result)
    "posthoc_room_half": ["min_room_atr=0.4", "breakout_min_room_atr=0.5"],
    "posthoc_no_loss_lockout": ["max_consecutive_losses=99", "cooldown_after_loss_minutes=0"],
    # 9 Nov 2026 entry-timing programme (docs/STRATEGY_LAB.md; T1/T2 at 12:00, T3 at 14:25,
    # registered before any result; Bonferroni alpha 0.05/3; live-sized like baseline_nov03).
    "timing_baseline_nov09": [],
    "timing_t1_pullback": ["entry_timing=t1"],
    "timing_t2_skip_extended": ["entry_timing=t2"],
    "timing_t3_acceptance": ["entry_timing=t3"],
    # 23 Dec 2026, registered before any result (docs/DIRECTIONAL_FIXES.md): three evidence rules
    # that scored or exited in the wrong direction, corrected together, against a fresh baseline.
    "baseline_dec23": [],
    "directional_fixes_dec23": ["directional_fixes=true"],
}
LIVE_SIZED = ["paper_capital=200000", "max_risk_per_trade_percent=1", "max_daily_loss_percent=15",
              "lot_size=65"]
_LIVE_SIZED_PREFIX = "timing_"


def main(names) -> int:
    for name in names or list(VARIANTS):
        command = [sys.executable, "-m", "research.backtest", "--label", name, "--workers", "6"]
        items = VARIANTS[name] + (LIVE_SIZED if name.startswith(_LIVE_SIZED_PREFIX) else [])
        for item in items:
            command += ["--set", item]
        subprocess.run(command, cwd=ROOT, check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
