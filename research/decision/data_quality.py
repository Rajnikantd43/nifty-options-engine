"""Per-session market-data quality of the live recordings (read-only).

For each recorded session: live NIFTY 5m bars vs the downloaded history store
(coverage and close differences, never overwriting either), option-chain snapshot
cycles, health-blocked engine cycles (from decision proposals when present) and F3
futures tick coverage. Measurement only; no returns are computed.

    python -m research.decision.data_quality
"""

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.download_history import HISTORY_DIR, in_session  # noqa: E402

NIFTY = "NSE_INDEX|Nifty 50"
TICKS = Path(r"C:\NiftyData\ticks")
CONTINUOUS_LAST = "15:10"          # since 2026-08-03 no real bars after the 15:10 bar


def _csv(path):
    if not path.exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def history_closes(day):
    return {r["timestamp"]: float(r["close"]) for r in _csv(HISTORY_DIR / "index" / f"NIFTY_5m_{day[:7]}.csv")
            if r["timestamp"].startswith(day) and in_session(r["timestamp"])}


def session(day_dir: Path, decisions_dir: Path):
    day = day_dir.name
    live = {r["timestamp"]: float(r["close"]) for r in _csv(day_dir / "candles_5m.csv")
            if r.get("instrument_key") == NIFTY and r["timestamp"].startswith(day) and in_session(r["timestamp"])
            and r.get("closed", "true") != "false"}
    hist = history_closes(day)
    common = sorted(set(live) & set(hist))
    diffs = [abs(live[t] - hist[t]) for t in common if t[11:16] <= CONTINUOUS_LAST]
    chain_cycles = len({r["timestamp"] for r in _csv(day_dir / "option_chain.csv")})
    blocked = cycles = None
    path = decisions_dir / f"{day}.jsonl"
    if path.exists():
        lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]
        cycles = len(lines)
        blocked = sum("HEALTH_BLOCKED" in p["reasons"] for p in lines)
    ticks = None
    tick_dir = TICKS / day
    if tick_dir.exists():
        try:
            from research.orderflow_bars import bars
            fut = bars(day)
            ticks = {"bars": len(fut), "bars_with_gap_over_10s": sum((b.get("max_gap_s") or 0) > 10 for b in fut)}
        except Exception as error:                      # report, never guess
            ticks = {"error": type(error).__name__}
    return {"day": day, "live_bars": len(live), "history_bars": len(hist), "live_missing_vs_history": len(set(hist) - set(live)),
            "compared_bars": len(diffs), "max_close_diff": round(max(diffs), 2) if diffs else None,
            "bars_diff_over_0_5": sum(d > 0.5 for d in diffs), "chain_cycles": chain_cycles,
            "engine_cycles": cycles, "health_blocked_cycles": blocked, "futures_ticks": ticks}


def main() -> int:
    import logging
    logging.disable(logging.CRITICAL)
    from app.config.settings import load_settings
    data = load_settings().storage.data_path()
    research = load_settings().storage.research_path()
    rows = [session(d, research / "decisions")
            for d in sorted(p for p in data.iterdir() if p.is_dir() and p.name[:2] == "20")]
    out = research / "data_quality"
    out.mkdir(parents=True, exist_ok=True)
    (out / "sessions.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    for r in rows:
        t = r["futures_ticks"] or {}
        print(f"{r['day']} live {r['live_bars']:>2}/hist {r['history_bars']:>2} missing {r['live_missing_vs_history']:>2} "
              f"| close diff max {r['max_close_diff'] if r['max_close_diff'] is not None else '-'} (>0.5: {r['bars_diff_over_0_5']}/{r['compared_bars']}) "
              f"| chain cycles {r['chain_cycles']:>3} | blocked {r['health_blocked_cycles']}/{r['engine_cycles']} "
              f"| F3 bars {t.get('bars', '-')} gaps>10s {t.get('bars_with_gap_over_10s', t.get('error', '-'))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
