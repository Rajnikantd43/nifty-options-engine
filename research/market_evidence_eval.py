"""Market Evidence v1 evaluation: does the evidence separate the CURRENT engine's candidates?

    python -m research.market_evidence_eval [--root <data root>] [--development <replay root>]

Question 1 is NOT "does a new strategy make money". It is whether candidates the
evidence supports, conflicts with, is neutral on, or cannot judge (groups A-D) have
materially different outcomes. Then single features, then the frozen ablation.

Rules and thresholds are frozen in docs/STRATEGY_LAB.md (2026-11-06) BEFORE any
result is seen. Nothing here is tuned. Outcome units:
  net_proxy_30m   directional index points over 30 minutes minus the median ATM
                  all-in hurdle (5.3 pts): a cost PROXY for candidates not traded
  trade_R         paper-trade net P&L / initial risk, for entries actually taken
Confidence intervals: day-block bootstrap (sessions resampled whole), 95%.
Sample warnings: n < 30 "TOO FEW: no conclusion"; n < 100 "PRELIMINARY".
`--development` adds replayed sessions as a separate, clearly labelled sample:
they were seen while building v1 and can never count as forward evidence.
"""

import argparse
import json
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

GROUPS = ("SUPPORTS", "CONFLICTS", "NEUTRAL", "INSUFFICIENT_DATA")
FROZEN = {"iv_rv_high": 1.5, "pivot_near_atr": 0.30, "spread_max": 0.005, "option_volume_high": 2.0,
          "rvol_high": 1.5, "min_n": 30, "preliminary_n": 100, "reps": 5000, "seed": 20261106}


def load(root):
    rows = []
    for folder in sorted(Path(root).glob("????-??-??")):
        ev = folder / "market_evidence.jsonl"
        out = folder / "market_evidence_outcomes.jsonl"
        if not ev.exists() or not out.exists():
            continue
        labels = {}
        for line in out.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                labels[item["cycle_timestamp"]] = item
            except (ValueError, KeyError):
                continue
        for line in ev.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("data_quality", {}).get("closing_session_bar"):
                continue
            record["outcome"] = labels.get(record["cycle_timestamp"], {})
            rows.append(record)
    return rows


def ci(pairs, reps, seed):
    by_day = defaultdict(list)
    for day, value in pairs:
        by_day[day].append(value)
    groups = list(by_day.values())
    if len(groups) < 2:
        return None, None
    rnd = random.Random(seed)
    means = sorted(statistics.fmean([v for _ in groups for v in rnd.choice(groups)]) for _ in range(reps))
    return means[int(0.025 * reps)], means[int(0.975 * reps) - 1]


def stats(rows, key="net_proxy_30m"):
    pairs = [(r["session_date"], r["outcome"].get(key)) for r in rows if r["outcome"].get(key) is not None]
    values = [v for _, v in pairs]
    n = len(values)
    if not n:
        return {"n": 0}
    lo, hi = ci(pairs, FROZEN["reps"], FROZEN["seed"])
    mfe = [r["outcome"].get("MFE_30m") for r in rows if r["outcome"].get("MFE_30m") is not None]
    mae = [r["outcome"].get("MAE_30m") for r in rows if r["outcome"].get("MAE_30m") is not None]
    warning = ("TOO FEW: no conclusion" if n < FROZEN["min_n"] else
               "PRELIMINARY" if n < FROZEN["preliminary_n"] else "")
    return {"n": n, "sessions": len({d for d, _ in pairs}), "win_rate": sum(v > 0 for v in values) / n,
            "mean": statistics.fmean(values), "median": statistics.median(values), "ci95": (lo, hi),
            "mfe_30m": statistics.fmean(mfe) if mfe else None, "mae_30m": statistics.fmean(mae) if mae else None,
            "warning": warning}


def fmt(name, s):
    if not s.get("n"):
        return f"  {name:44} n=0"
    lo, hi = s["ci95"]
    band = "n/a" if lo is None else f"[{lo:+.2f}, {hi:+.2f}]"
    extra = (f" MFE {s['mfe_30m']:.1f} MAE {s['mae_30m']:.1f}" if s.get("mfe_30m") is not None
             and s.get("mae_30m") is not None else "")
    return (f"  {name:44} n={s['n']:4} days={s['sessions']:3} win {s['win_rate']:.0%} mean {s['mean']:+.2f} "
            f"median {s['median']:+.2f} CI {band}{extra} {s['warning']}")


def direction(r):
    return 1 if r.get("existing_signal") == "CALL_CANDIDATE" else -1


def _g(r, group, name):
    return ((r.get("groups") or {}).get(group, {}).get(name) or {}).get("value")


def feature_splits(cands):
    """Pre-registered single-feature comparisons (labels fixed before any result)."""
    def interaction(r):
        state = r.get("level_interaction") or ""
        return "ACCEPTED" if state.startswith("ACCEPTED") else "REJECTED" if state.startswith("REJECTED") else None
    def flow_aligned(r):
        state = r.get("order_flow_state") or ""
        if "PRESSURE" not in state:
            return None
        same = state.startswith("BUY") == (direction(r) > 0)
        return f"{'with' if same else 'against'} candidate, {state.rsplit('_', 1)[-1].lower()}"
    def pivot_near(r):
        atr = _g(r, "structure", "atr")
        d = [r.get(k) for k in ("pivot_P_distance", "pivot_R1_distance", "pivot_S1_distance")]
        if not atr or any(v is None for v in d):
            return None
        return "near pivot" if min(abs(v) for v in d) <= FROZEN["pivot_near_atr"] * atr else "not near"
    def opt_volume(r):
        ratio = r.get("CE_volume_ratio") if direction(r) > 0 else r.get("PE_volume_ratio")
        return None if ratio is None else ("anomaly" if ratio >= FROZEN["option_volume_high"] else "normal")
    return {
        "accepted vs rejected breakout": interaction,
        "high RVOL vs normal": lambda r: None if r.get("futures_rvol") is None else
            ("high" if r["futures_rvol"] >= FROZEN["rvol_high"] else "normal"),
        "order flow effective vs absorbed": flow_aligned,
        "high IV/RV vs normal": lambda r: None if r.get("IV_RV_ratio") is None else
            ("high" if r["IV_RV_ratio"] >= FROZEN["iv_rv_high"] else "normal"),
        "IFVG present vs absent": lambda r: None if r.get("ifvg_state") is None else
            ("present" if r["ifvg_state"] in ("BROKEN", "RETESTED") else "absent"),
        "pivot proximity": pivot_near,
        "option-volume anomaly (candidate side)": opt_volume,
    }


def opposes(r, families):
    votes = (r.get("summary") or {}).get("family_votes") or {}
    d = direction(r)
    return any(votes.get(f) == -d for f in families)


ABLATION = {   # frozen filters: a candidate is DROPPED when the rule says so
    "baseline current engine": lambda r: False,
    "+ structure (trend, levels)": lambda r: opposes(r, ("TREND", "LEVELS")),
    "+ structure + futures": lambda r: opposes(r, ("TREND", "LEVELS", "FUTURES")),
    "+ structure + futures + order flow": lambda r: opposes(r, ("TREND", "LEVELS", "FUTURES", "ORDER_FLOW")),
    "+ volatility (drop IV/RV >= 1.5)": lambda r: (r.get("IV_RV_ratio") or 0) >= FROZEN["iv_rv_high"],
    "+ options context (drop ATM spread >= 0.5%)": lambda r: (r.get("option_spread") or 0) >= FROZEN["spread_max"],
    "+ all evidence": lambda r: (opposes(r, ("TREND", "LEVELS", "FUTURES", "ORDER_FLOW"))
                                 or (r.get("IV_RV_ratio") or 0) >= FROZEN["iv_rv_high"]
                                 or (r.get("option_spread") or 0) >= FROZEN["spread_max"]),
}


def report(rows, label):
    cands = [r for r in rows if r.get("existing_signal") in ("CALL_CANDIDATE", "PUT_CANDIDATE")]
    lines = [f"== {label}: {len(rows)} cycles, {len(cands)} current-engine candidates, "
             f"{len({r['session_date'] for r in rows})} sessions =="]
    lines.append("1. Groups A-D (net_proxy_30m = 30m directional points - 5.3 pt cost proxy)")
    for g in GROUPS:
        lines.append(fmt(g, stats([r for r in cands if r.get("relation_to_existing") == g])))
    # Entry cycles only, one row per trade (evidence as it was at entry).
    taken, seen = [], set()
    for r in cands:
        trade_id = r.get("paper_trade_id")
        if (r.get("existing_entry_taken") and trade_id and trade_id not in seen
                and (r["outcome"].get("trade") or {}).get("trade_R") is not None):
            seen.add(trade_id)
            taken.append(r)
    lines.append("   Paper entries taken (trade_R):")
    for g in GROUPS:
        sub = [{**r, "outcome": {"trade_R": r["outcome"]["trade"]["trade_R"]}} for r in taken
               if r.get("relation_to_existing") == g]
        lines.append(fmt(g, stats(sub, "trade_R")))
    lines.append("2. Single features (candidates; net_proxy_30m)")
    for name, fn in feature_splits(cands).items():
        buckets = defaultdict(list)
        for r in cands:
            key = fn(r)
            if key is not None:
                buckets[key].append(r)
        lines.append(f"  {name}:")
        for key in sorted(buckets):
            lines.append("  " + fmt(key, stats(buckets[key])))
    lines.append("3. Ablation (frozen filters; candidates kept)")
    base = stats(cands)
    for name, drop in ABLATION.items():
        kept = [r for r in cands if not drop(r)]
        s = stats(kept)
        delta = (s["mean"] - base["mean"]) if s.get("n") and base.get("n") else None
        lines.append(fmt(name, s) + ("" if delta is None else f" delta {delta:+.2f}"))
    return lines


def main(argv=None):
    from app.config.settings import load_settings
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    parser.add_argument("--development", default=None, help="replay root (development sample, never forward evidence)")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else load_settings().storage.data_path()
    lines = ["Market Evidence v1 evaluation. No edge is declared unless a group has n >= 100 and a CI "
             "that excludes zero, on FORWARD shadow sessions, in the single registered evaluation."]
    lines += by_configuration(load(root), "FORWARD shadow sample")
    if args.development:
        lines += by_configuration(load(args.development), "DEVELOPMENT sample (replayed, seen during build; NOT evidence)")
    print("\n".join(lines))
    return 0


def registered():
    """(evidence_version, config fingerprint) frozen in docs/STRATEGY_LAB.md (MEV1)."""
    from app.market_evidence import EVIDENCE_VERSION
    from app.market_evidence.config import EvidenceThresholds
    return EVIDENCE_VERSION, EvidenceThresholds().fingerprint()


def by_configuration(rows, label):
    """Never pool records made under different definitions: the registered configuration
    is the evaluated sample; any other one is reported separately and labelled."""
    groups = defaultdict(list)
    for r in rows:
        groups[(r.get("evidence_version"), r.get("config_fingerprint"))].append(r)
    main_key = registered()
    lines = report(groups.pop(main_key, []), f"{label} [registered {main_key[0]} / {main_key[1]}]")
    for (version, fingerprint), subset in sorted(groups.items(), key=lambda kv: str(kv[0])):
        lines += report(subset, f"{label} [OTHER configuration {version} / {fingerprint}: NOT the registered "
                                f"sample, never pooled]")
    return lines


if __name__ == "__main__":
    raise SystemExit(main())
