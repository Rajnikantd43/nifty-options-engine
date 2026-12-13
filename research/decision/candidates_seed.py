"""Seed the candidate register with the project's actual candidates and evidence (2026-10-17).

    python -m research.decision.candidates_seed      -> data/research/candidates/registry.jsonl

Idempotent. Statuses follow recorded assessments; nothing here is promoted.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.decision.candidate import BASELINE_ID, Status, StrategyCandidate, register  # noqa: E402

IS_OPT = {"is": "2024-10-01..2026-01-31", "oos": "2026-02-01..2026-10-06 (EXPOSED)", "forward": "2026-10-12.. (locked)"}
EXPOSED = ("index 2022-01..2026-01", "options 2024-10..2026-10-06")


def candidates():
    return [
        StrategyCandidate(
            BASELINE_ID, "1", "Abstaining beats every candidate without positive prospective evidence.", ("ANY",),
            (("none", 10**9),), "never enters", "-", "-", "-", "-", "none", "zero cost", "no exposure",
            {"forward": "always"}, (), Status.SHADOW_FORWARD,
            evidence=("31 gated configurations failed; regime_study ER1 fail",)),
        StrategyCandidate(
            "ENGINE-FROZEN", "prod-2026-10", "Production deterministic engine (signal_engine + filters + AI review).",
            ("ANY",), (("nifty_5m", 300), ("option_chain", 180), ("india_vix", 300)),
            "app/analysis/signal_engine score >= threshold, room/chase/IV filters, AI review",
            "app/positions/exit_engine (stop, target, structure, momentum, time)", "1.2 x ATR (spot)",
            "2.0 x ATR (spot)", "exit rules + stale data", "ATM-ish weekly CE/PE via contract_selector",
            "real expired options, modelled half-spread max(0.05, 0.25%), statutory charges",
            "settings.risk (unchanged)", IS_OPT, EXPOSED, Status.REJECTED,
            rejection_reason="about -0.15R/trade IS and OOS on real option history; 15 variants fail; "
                             "ER1 efficiency gate fails (kept -Rs 314/trade); still -Rs 280/trade with measured "
                             "real spreads",
            evidence=("assessments/engine_backtest.json", "assessments/regime_study_vx1_er1.json")),
        StrategyCandidate(
            "TREND-PLAYBOOK", "T2-T3-2026-10-16", "Trend-day pullback entries with trailing or time exits.",
            ("TRENDING",), (("nifty_5m", 300),), "TD-v0 fires, pullback to EMA20, break of pullback bar",
            "3-bar trailing stop (T2) / 15:10 (T3)", "pullback extreme -/+ 0.1 ATR", "none (trail/time)",
            "stop", "ATM weekly", "real expired options", "1 lot", IS_OPT, EXPOSED, Status.REJECTED,
            rejection_reason="T1-T3 IS fail: continuation after detection is a coin flip; about -0.19R",
            evidence=("assessments/trend_day_t1_t3.json",), post_hoc=True),
        StrategyCandidate(
            "S3-GAPFILL", "S3-exec-v2-2026-10-09", "Small opening gaps that stall by 09:25 partly fill.",
            ("ANY",), (("nifty_5m", 300), ("prev_close", 86400)), "app/strategies/s3_gap_fill.py (frozen)",
            "registered S3 exits", "registered", "registered", "registered", "ATM weekly, live quote",
            "execution protocol S3-exec-v2", "1 lot paper", {"forward": "2026-10-12.."}, EXPOSED,
            Status.SHADOW_FORWARD, evidence=("round 2 IS n=40 +0.24R CI crosses 0", "forward tracker since 2026-10-12")),
        StrategyCandidate(
            "VX1-F", "1", "Forecaster, not a trade rule: when 1h realized/implied volatility is in its top IS "
            "tercile, P(|60m move| >= the live ATM cost hurdle) is higher than in the bottom tercile.",
            ("ANY",), (("nifty_5m", 300), ("india_vix", 300), ("option_chain", 180)),
            "none - logs a forecast each cycle 10:15-14:05 with created/available/due times",
            "forecast matures at t+60m; scored on the official 5m bar", "-", "-",
            "stale inputs -> no forecast (reason logged)", "none", "live ATM hurdle from the recorded quote",
            "no position", {"is": "2022-01-03..2026-01-31 (VX1 predictive PASS, economic FAIL)",
                            "forward": "20 sessions after owner approval"}, EXPOSED, Status.PROPOSED,
            evidence=("assessments/regime_study_vx1_er1.json", "reports/regime_study_is.txt"),
            notes={"cut_points_rv_over_iv": [0.402, 0.576], "requires": "owner approval to log forecasts"}),
    ]


def main() -> int:
    from app.config.settings import load_settings
    path = load_settings().storage.research_path() / "candidates" / "registry.jsonl"
    for c in candidates():
        print(f"{c.strategy_id:<16} {c.version:<22} {c.status.value:<15} {'added' if register(path, c) else 'unchanged'}")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
