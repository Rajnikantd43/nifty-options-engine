"""Nightly learning loop for the paper engine (owner request 28 Oct 2026).

Question asked every night: can a rule learned ONLY from earlier trades make the
LATER trades profitable? Two honest tests, both on data the rule never saw:

1. Walk-forward: for each month, learn skip-rules from all earlier months and
   score them on that month (history in-sample ledger + recorded paper trades).
2. Forward: tonight's rule is written once to filters.jsonl; a paper trade is
   scored by the newest rule whose created_at is before the trade's opened_at
   (30 Oct, review R2: actual times, not the rule's date label). This validates
   the adaptive procedure (each trade judged by the rule in force when it opened),
   not tonight's rule in particular.

Paper trades (30 Oct, review R1): only sessions from the session-monitor protocol
start (2026-10-08; earlier folders are September fixtures) that pass its finality
check (run manifest CLOSED and drained, verified session end) and whose strict
evidence job did not fail; a trade needs its opening signal row. Every exclusion
is reported with its reason.

5 Nov (owner: start flexible, tighten on evidence): that whole-session rule is
kept as the STRICT comparison (v1). Eligibility v2 judges each trade on its own
records instead: a session is excluded only when it predates the protocol, a
journal position is still open at its end, or its safety marker reports
unresolved exposure; a trade then counts when its final journal record is
closed and matches the trade row and its P&L adds up (realised + partial -
charges = total). Session faults such as a chain timeout or a late email no
longer exclude a session; they are listed as admitted, and the strict v1
forward result is reported beside the v2 one.

Learning = skip a bucket (regime, time of day, weekday, direction, expiry,
score margin, trend alignment, confidence) whose trades lose with 95% one-sided
bootstrap confidence. Status is PROMOTE_READY only when both tests are
positive with their CI above zero. Report only: nothing here changes engine
rules; a PROMOTE_READY rule is applied by an owner-approved release.

The locked out-of-sample history window (after 2026-01-31) is never read.

    python -m research.learning_loop --day 2026-10-28
"""

import argparse
import csv
import json
import random
import statistics
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HISTORY = Path(r"C:\NiftyData\history\backtests")
JOBS = ROOT / "research" / "reports" / "daily" / "jobs"
ELIGIBILITY = "paper-eligibility-v2-2026-11-05"
STRICT_ELIGIBILITY = "paper-eligibility-v1-2026-10-30"
TOLERANCE = 0.05                                  # rupees: CSV rounding of journal floats
LEDGERS = ("baseline_20261013.csv", "baseline.csv")
IS_END = "2026-01-31"
BUDGET = 2000.0                                   # R = net rupees / risk budget
FEATURES = ("regime", "confidence", "direction", "weekday", "tod", "dteb", "margin", "align")
MIN_BUCKET = 40
MAX_SKIPS = 4
WARMUP_MONTHS = 6
WF_MIN_KEPT = 100
FORWARD_MIN_KEPT = 20
REPS = 2000
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _tod(clock):
    minutes = int(clock[:2]) * 60 + int(clock[3:5])
    return ("09:15-10:00" if minutes < 600 else "10:00-11:30" if minutes < 690
            else "11:30-13:30" if minutes < 810 else "13:30+")


def trade(day, clock, direction, regime, confidence, dte, bull, bear, net, source, opened_at=None):
    margin = abs(bull - bear) if bull is not None and bear is not None else None
    return {"day": day, "month": day[:7], "source": source, "R": net / BUDGET, "opened_at": opened_at,
            "regime": regime or "?", "confidence": confidence or "?", "direction": direction,
            "weekday": WEEKDAYS[date.fromisoformat(day).weekday()], "tod": _tod(clock),
            "dteb": "0-1" if dte <= 1 else "2-3" if dte <= 3 else "4+",
            "margin": "?" if margin is None else "<5" if margin < 5 else "5-7" if margin < 7 else "7+",
            "align": "with" if (direction, regime) in (("CALL", "TRENDING_UP"), ("PUT", "TRENDING_DOWN")) else "not"}


def history_trades(folder=HISTORY):
    path = next((folder / name for name in LEDGERS if (folder / name).is_file()), None)
    if path is None:
        return []
    out = []
    with path.open(encoding="utf-8") as handle:
        for r in csv.DictReader(handle):
            if r["day"] > IS_END:                 # never read the locked OOS window
                continue
            out.append(trade(r["day"], r["opened"], r["direction"], r["regime"], r["confidence"],
                             int(r["dte"]), float(r["bull"]), float(r["bear"]), float(r["net"]), "history"))
    return out


def _read(path):
    try:
        with path.open(encoding="utf-8") as handle:
            return list(csv.DictReader(handle))
    except (OSError, csv.Error):
        return []


def _runs(data_dir):
    out = []
    for path in sorted((Path(data_dir) / "runs").glob("*.json")):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def session_exclusions(data_dir, day, runs, jobs_dir=JOBS):
    """[] when a recorded session may train or score rules, else the reasons. Reuses the
    session monitor's protocol start and finality check (research.session_learning)."""
    from research import session_learning
    first = json.loads(session_learning.PROTOCOL.read_text(encoding="utf-8"))["first_recorded_session"]
    if day < first:
        return ["BEFORE_PROTOCOL_START"]
    reasons = session_learning.finality(Path(data_dir), day, runs)
    try:
        job = json.loads((Path(jobs_dir) / f"{day}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        job = {}
    if job.get("state") == "FAILED":
        reasons.append("STRICT_EVIDENCE_FAILED")
    return reasons


def journal(folder):
    """Final journal record per position (position_state.csv, last row wins)."""
    out = {}
    for r in _read(folder / "position_state.csv"):
        try:
            position = json.loads(r["state_json"])["position"]
            out[r["position_id"]] = position if isinstance(position, dict) else None
        except (KeyError, TypeError, ValueError):
            out[r.get("position_id")] = None              # unreadable: never verifies
    return out


def markers(data_dir, day):
    """Safety markers of the day: archived unclean ones and the current marker if it is that day's."""
    data_dir, found = Path(data_dir), []
    paths = sorted(data_dir.glob(f"safety_session.unclean-{day}-*.json"))
    current = data_dir / "safety_session.json"
    for path in paths + ([current] if current.is_file() else []):
        try:
            marker = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(marker, dict):
                raise ValueError("not an object")
        except (OSError, ValueError):
            # Codex 5 Nov: an unreadable marker proves nothing about exposure. The current
            # marker's day is unknown then, so its last write time stands in for it.
            if path == current:
                try:
                    if datetime.fromtimestamp(path.stat().st_mtime).date().isoformat() != day:
                        continue
                except OSError:
                    pass
            found.append({"state": "UNREADABLE"})
            continue
        if path == current and not str(marker.get("started_at", "")).startswith(day):
            continue
        found.append(marker)
    return found


def flexible_exclusions(strict, positions, day_markers):
    """v2: the reasons that still exclude a whole session."""
    reasons = [r for r in strict if r == "BEFORE_PROTOCOL_START"]
    if any(p is None for p in positions.values()):           # exposure unknown (Codex 5 Nov)
        reasons.append("JOURNAL_RECORD_UNREADABLE")
    if any(p is not None and p.get("is_open") for p in positions.values()):
        reasons.append("JOURNAL_POSITION_OPEN_AT_END")
    if any(m.get("exposure_unresolved") or m.get("open_position_id") or m.get("unresolved_transitions")
           for m in day_markers):
        reasons.append("EXPOSURE_UNRESOLVED")
    # Codex 5 Nov: an unclean marker must state exposure_unresolved=false to count as flat. An
    # ARMED marker (shutdown never written) or an older marker without the field proves nothing.
    elif any(m.get("state") != "CLEAN" and m.get("exposure_unresolved") is not False for m in day_markers):
        reasons.append("EXPOSURE_UNCONFIRMED")
    return reasons


def _same(a, b):
    return abs(float(a) - float(b)) <= TOLERANCE


def verify(row, position):
    """[] when the trade row is backed by its own closed journal record and its P&L adds up."""
    if position is None:
        return ["JOURNAL_RECORD_MISSING"]
    if position.get("is_open") or not position.get("closed_at"):
        return ["JOURNAL_NOT_CLOSED"]
    if "charges" not in row or position.get("charges") is None:
        return ["NO_COST_MODEL"]                          # early format: gross P&L, not comparable
    try:
        if (str(position["closed_at"])[:19] != row["closed_at"][:19]
                or position.get("exit_reason") != row["exit_reason"]
                or not all(_same(position[k], row[k] or 0) for k in
                           ("exit_premium", "realised_pnl", "partial_pnl", "charges"))):
            return ["JOURNAL_MISMATCH"]
        if not _same(float(row["realised_pnl"] or 0) + float(row["partial_pnl"] or 0)
                     - float(row["charges"] or 0), row["total_pnl"]):
            return ["PNL_DOES_NOT_ADD_UP"]
    except (KeyError, TypeError, ValueError):
        return ["UNREADABLE_TRADE_ROW"]
    return []


def paper_trades(data_dir, through, jobs_dir=JOBS, excluded=None, admitted=None):
    """Closed engine paper trades eligible under v2, with the signal row that opened them;
    each is marked `strict` when its session also passes v1. Exclusions are appended to
    `excluded` as {day, position_id?, trades, reasons}; sessions v1 would have excluded
    but v2 admits are appended to `admitted` as {day, trades, strict_reasons}."""
    out = []
    excluded = [] if excluded is None else excluded
    admitted = [] if admitted is None else admitted
    runs = _runs(data_dir)
    for folder in sorted(p for p in Path(data_dir).glob("20??-??-??") if p.is_dir() and p.name <= through):
        closed = {}
        for r in _read(folder / "paper_trades.csv"):
            if r.get("closed_at"):
                closed[r["position_id"]] = r
        if not closed:
            continue
        strict = session_exclusions(data_dir, folder.name, runs, jobs_dir)
        positions = journal(folder)
        reasons = flexible_exclusions(strict, positions, markers(data_dir, folder.name))
        if reasons:
            excluded.append({"day": folder.name, "trades": len(closed), "reasons": reasons})
            continue
        signals = {r["timestamp"][:19]: r for r in _read(folder / "signals.csv")}
        kept = 0
        for r in closed.values():
            try:
                failed = verify(r, positions.get(r["position_id"]))
                if failed:
                    excluded.append({"day": folder.name, "position_id": r["position_id"],
                                     "trades": 1, "reasons": failed})
                    continue
                s = signals.get(r["opened_at"][:19])
                if s is None:
                    excluded.append({"day": folder.name, "position_id": r["position_id"],
                                     "trades": 1, "reasons": ["NO_ENTRY_SIGNAL_ROW"]})
                    continue
                bull = float(s["bullish_score"]) if s.get("bullish_score") else None
                bear = float(s["bearish_score"]) if s.get("bearish_score") else None
                dte = (date.fromisoformat(r["expiry"]) - date.fromisoformat(folder.name)).days
                t = trade(folder.name, r["opened_at"][11:16], r["direction"], s.get("regime"),
                          r.get("confidence"), dte, bull, bear, float(r["total_pnl"]), "paper",
                          opened_at=r["opened_at"])
                t["strict"] = not strict
                out.append(t)
                kept += 1
            except (KeyError, ValueError):
                excluded.append({"day": folder.name, "position_id": r.get("position_id"),
                                 "trades": 1, "reasons": ["UNREADABLE_TRADE_ROW"]})
        if strict and kept:
            admitted.append({"day": folder.name, "trades": kept, "strict_reasons": strict})
    return out


def ci_low(values, seed=20261028):
    if len(values) < 2:
        return None
    rnd = random.Random(seed)
    means = sorted(statistics.fmean(rnd.choices(values, k=len(values))) for _ in range(REPS))
    return means[int(0.05 * REPS)]


def learn(train):
    """Greedy skip-rules: at most MAX_SKIPS buckets that lose with 95% confidence."""
    candidates = sorted({(f, t[f]) for t in train for f in FEATURES if t[f] != "?"})
    skips, kept = [], list(train)
    for _ in range(MAX_SKIPS):
        best = None
        for feature, value in candidates:
            if [feature, value] in skips:
                continue
            bucket = [t["R"] for t in kept if t[feature] == value]
            if len(bucket) < MIN_BUCKET:
                continue
            upper = -ci_low([-x for x in bucket])
            mean = statistics.fmean(bucket)
            if upper < 0 and (best is None or mean < best[0]):
                best = (mean, feature, value)
        if best is None:
            break
        skips.append([best[1], best[2]])
        kept = [t for t in kept if t[best[1]] != best[2]]
    return skips


def skipped(t, skips):
    return any(t[feature] == value for feature, value in skips)


def summary(values):
    return {"n": len(values), "mean_R": round(statistics.fmean(values), 4) if values else None,
            "ci_low": None if ci_low(values) is None else round(ci_low(values), 4),
            "total_R": round(sum(values), 2)}


def walk_forward(trades):
    months = sorted({t["month"] for t in trades})
    kept, everything, folds = [], [], []
    for month in months[WARMUP_MONTHS:]:
        skips = learn([t for t in trades if t["month"] < month])
        test = [t for t in trades if t["month"] == month]
        keep = [t["R"] for t in test if not skipped(t, skips)]
        kept += keep
        everything += [t["R"] for t in test]
        folds.append({"month": month, "trades": len(test), "kept": len(keep), "skips": skips})
    return {"all": summary(everything), "kept": summary(kept), "folds": folds}


def passes(stats, minimum):
    return (stats["n"] >= minimum and stats["mean_R"] is not None and stats["mean_R"] > 0
            and stats["ci_low"] is not None and stats["ci_low"] > 0)


def load_filters(path):
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def _when(stamp):
    try:
        moment = datetime.fromisoformat(stamp)
        return moment if moment.tzinfo else None
    except (TypeError, ValueError):
        return None


def forward(paper, filters):
    """Score each paper trade with the newest rule CREATED before the trade opened."""
    timed = sorted(((_when(f.get("created_at")), f) for f in filters if _when(f.get("created_at"))),
                   key=lambda pair: pair[0])
    kept, skipped_R, scored, versions = [], [], 0, {}
    for t in paper:
        opened = _when(t.get("opened_at"))
        prior = [f for created, f in timed if opened and created < opened]
        if not prior:
            continue
        scored += 1
        versions[prior[-1]["version"]] = versions.get(prior[-1]["version"], 0) + 1
        (skipped_R if skipped(t, prior[-1]["skips"]) else kept).append(t["R"])
    return {"scored": scored, "kept": summary(kept), "skipped": summary(skipped_R), "rules_used": versions}


def run(day, data_dir, out_dir, history_dir=HISTORY, jobs_dir=JOBS, now=None):
    now = now or datetime.now().astimezone()
    history = history_trades(history_dir)
    excluded, admitted = [], []
    paper = paper_trades(data_dir, day, jobs_dir, excluded, admitted)
    trades = sorted(history + paper, key=lambda t: (t["day"], t["tod"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    ledger = out_dir / "filters.jsonl"
    filters = load_filters(ledger)
    fwd = forward(paper, filters)                       # scored before tonight's rule exists
    strict_paper = [t for t in paper if t.get("strict")]
    strict = {"eligibility": STRICT_ELIGIBILITY, "paper_trades": len(strict_paper),
              "forward": forward(strict_paper, filters)}
    wf = walk_forward(trades)
    skips = learn(trades)
    if not any(f["version"] == day for f in filters):  # write-once per day
        record = {"version": day, "created_at": now.isoformat(timespec="seconds"),
                  "trained_on": {"history": len(history), "paper": len(paper)},
                  "eligibility": ELIGIBILITY, "skips": skips}
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    wf_pass, fwd_pass = passes(wf["kept"], WF_MIN_KEPT), passes(fwd["kept"], FORWARD_MIN_KEPT)
    status = ("PROMOTE_READY" if wf_pass and fwd_pass else
              "WALK_FORWARD_PASS_AWAITING_FORWARD" if wf_pass else "NO_EDGE_FOUND")
    report = {"day": day, "status": status, "history_trades": len(history), "paper_trades": len(paper),
              "eligibility": ELIGIBILITY, "excluded_paper": excluded, "admitted_despite_faults": admitted,
              "strict_v1": strict, "walk_forward": wf, "forward": fwd, "current_rule": skips,
              "gates": {"walk_forward": f"kept n>={WF_MIN_KEPT}, mean R>0, 95% CI low>0",
                        "forward": f"kept n>={FORWARD_MIN_KEPT}, mean R>0, 95% CI low>0"}}
    (out_dir / "latest.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    (out_dir / f"{day}.md").write_text(markdown(report), encoding="utf-8")
    return report


def _fmt(stats):
    if not stats["n"]:
        return "n=0"
    low = "n/a" if stats["ci_low"] is None else f"{stats['ci_low']:+.3f}"
    return f"n={stats['n']} mean {stats['mean_R']:+.3f}R (CI low {low}), total {stats['total_R']:+.1f}R"


def markdown(r):
    wf, fwd = r["walk_forward"], r["forward"]
    lines = [f"# Learning loop {r['day']}: {r['status']}", "",
             "Report only. Rules are learned from earlier trades and judged on later ones.", "",
             f"Data: {r['history_trades']} history trades (in-sample window only) + {r['paper_trades']} paper trades "
             f"from eligible sessions ({r['eligibility']}).", ""]
    excluded = r.get("excluded_paper") or []
    if excluded:
        lines += [f"Excluded paper trades: {sum(e['trades'] for e in excluded)}"]
        lines += [f"- {e['day']}{' ' + e['position_id'] if e.get('position_id') else ''}: {', '.join(e['reasons'])}"
                  for e in excluded]
        lines += [""]
    admitted = r.get("admitted_despite_faults") or []
    if admitted:
        lines += [f"Admitted despite session faults (each trade verified against its journal): "
                  f"{sum(a['trades'] for a in admitted)}"]
        lines += [f"- {a['day']}: {', '.join(a['strict_reasons'])}" for a in admitted]
        lines += [""]
    lines += ["## Walk-forward (each month judged by rules learned before it)",
              f"- all trades: {_fmt(wf['all'])}", f"- kept by learned rules: {_fmt(wf['kept'])}", "",
              "## Forward (each paper trade judged by the rule in force when it opened)",
              f"- scored: {fwd['scored']}", f"- kept: {_fmt(fwd['kept'])}", f"- skipped: {_fmt(fwd['skipped'])}",
              "- this validates the adaptive procedure, not tonight's rule in particular", ""]
    strict = r.get("strict_v1")
    if strict:
        lines += [f"## Strict comparison ({strict['eligibility']}: whole session must be clean)",
                  f"- paper trades: {strict['paper_trades']}", f"- forward scored: {strict['forward']['scored']}",
                  f"- forward kept: {_fmt(strict['forward']['kept'])}", ""]
    lines += ["## Current rule (skip these buckets)"]
    lines += [f"- {feature} = {value}" for feature, value in r["current_rule"]] or ["- none: no bucket loses with 95% confidence"]
    lines += ["", "## Gates", f"- walk-forward: {r['gates']['walk_forward']}", f"- forward: {r['gates']['forward']}",
              "", "PROMOTE_READY needs both. Skipping buckets that lose only trades less; it is not an edge "
              "unless the kept trades are profitable on data the rule never saw."]
    return "\n".join(lines) + "\n"


def headline(r):
    wf, fwd = r["walk_forward"], r["forward"]
    return (f"Learning: {r['status']}; walk-forward kept {_fmt(wf['kept'])} vs all {_fmt(wf['all'])}; "
            f"forward kept {_fmt(fwd['kept'])}")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default=date.today().isoformat())
    parser.add_argument("--data-dir", default=str(ROOT / "data"))
    parser.add_argument("--out-dir", default=str(ROOT / "research" / "reports" / "learning"))
    args = parser.parse_args(argv)
    try:
        report = run(args.day, Path(args.data_dir), Path(args.out_dir))
    except Exception as error:                      # the watcher records rc; never a traceback storm
        print(f"Learning loop failed: {type(error).__name__}: {error}")
        return 2
    print(headline(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
