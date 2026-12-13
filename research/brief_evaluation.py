"""Registered 30-session evaluation of the 09:00 morning brief (lean-v2.1 cohort).

    python -m research.brief_evaluation                    counts only (blind)
    python -m research.brief_evaluation --release NAME     the one registered evaluation

Pre-registration: docs/STRATEGY_LAB.md, 2026-10-21 (written 20 Oct ~23:10) and its
00:35 addendum (cohort lean-v2.1-2026-10-21, write-once ledger). Built 2026-11-06,
before session 30, and not run on cohort outcomes before then.

Blindness: without --release only counts are printed (rows, admitted, sessions with
official bars). --release refuses until 30 sessions are admitted, scores exactly the
first 30, and writes one write-once result plus a journal line. A second release of
any name is refused, so the verdict is computed once.

Measures (unchanged from the registration):
- Gap: |implied_open - official open| vs the naive |previous official close - open|,
  paired session bootstrap of the mean difference (10,000 resamples, seed 20261021);
  useful if the 95% CI lies entirely below 0. Also the UP/DOWN/FLAT gap-call hit rate
  at +/-0.25%. UNAVAILABLE days are counted by gap_state, not scored.
- Lean: open-to-close hit rate on non-MIXED days with a Wilson 95% CI; useful if the
  lower bound is > 50% and > the majority-class rate. A flat day (close == open) is a
  miss for either lean.
- News: Spearman rho of news_score vs the open-to-close return and vs the gap, on days
  with news_weight >= 8, bootstrap 95% CI; useful if the CI excludes 0.
Effect of a useful result: the brief's wording only, never trading.

Outcomes come from the history store: published month files first, otherwise the
newest write-once staging snapshot of that month. Official open = 09:15 bar open,
official close = 15:25 bar close (since 2026-08-03 the 15:25 bar is the closing auction).
"""

import argparse
import csv
import json
import math
import os
import random
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.utils.evidence_guard import EvidenceCollision, append_line, canonical_json, sha256_file, write_once  # noqa: E402

COHORT_VERSION = "lean-v2.1-2026-10-21"
FIRST_DAY = "2026-10-21"
SESSIONS = 30
CUTOFF = time(9, 15)
IST = timezone(timedelta(hours=5, minutes=30))
RESAMPLES = 10_000
SEED = 20261021
GAP_THRESHOLD_PCT = 0.25
NEWS_MIN_WEIGHT = 8
SLOTS = 75                                   # 09:15 .. 15:25 inclusive, 5-minute bars
CLAIM = "release.claim"
HISTORY_DIR = Path(os.environ.get("HISTORY_DIR", r"C:\NiftyData\history"))


# ------------------------------------------------------------------ inputs
def ledger(path):
    path = Path(path)
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _stamp(text):
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def admitted(row):
    """Registered eligibility from the ledger alone (no outcome is read)."""
    if row.get("lean_version") != COHORT_VERSION or (row.get("day") or "") < FIRST_DAY:
        return False, "version"
    for field in ("generated_at", "recorded_at"):
        stamp = _stamp(row.get(field))
        if stamp is None or stamp.tzinfo is None:
            return False, "late"
        stamp = stamp.astimezone(IST)
        if stamp.date().isoformat() != row["day"] or stamp.time() >= CUTOFF:
            return False, "late"
    return True, ""


def _month_rows(path):
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def official_bars(history_dir=HISTORY_DIR):
    """{day: {"HH:MM": bar}} for NIFTY 5m: published month files, else the newest staging snapshot."""
    history_dir = Path(history_dir)
    files = {}
    for path in sorted((history_dir / "index").glob("NIFTY_5m_*.csv")):
        files.setdefault(path.stem.split("_")[-1], []).append(path)
    staged = {}
    for path in sorted((history_dir / "staging" / "index").glob("NIFTY_5m_*__*__*.csv")):
        month = path.name.split("__")[0].split("_")[-1]
        stamp = path.name.split("__")[1]
        if month not in staged or stamp > staged[month][0]:
            staged[month] = (stamp, path)
    days = {}
    published_days = set()
    for month, paths in files.items():
        for path in paths:
            for bar in _month_rows(path):
                day, clock = bar["timestamp"][:10], bar["timestamp"][11:16]
                days.setdefault(day, {})[clock] = bar
                published_days.add(day)
    for month, (_, path) in staged.items():
        for bar in _month_rows(path):
            day, clock = bar["timestamp"][:10], bar["timestamp"][11:16]
            if day in published_days:
                continue                      # a published day is never mixed with a snapshot
            days.setdefault(day, {})[clock] = bar
    return days


def complete(bars):
    if not bars:
        return False
    start = datetime(2000, 1, 1, 9, 15)
    return all((start + timedelta(minutes=5 * i)).strftime("%H:%M") in bars for i in range(SLOTS))


def sessions(days):
    """Ordered official sessions: day -> (open, close), or None when the day's bars are incomplete.

    Every day with any stored bar is a trading day, so an incomplete day is still the
    previous session of the next one and is never skipped over to an older close."""
    out = {}
    for day in sorted(days):
        out[day] = ((float(days[day]["09:15"]["open"]), float(days[day]["15:25"]["close"]))
                    if complete(days[day]) else None)
    return out


# ------------------------------------------------------------------ statistics
def wilson(hits, n, z=1.959963984540054):
    if n == 0:
        return None, None
    p = hits / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return centre - half, centre + half


def _ranks(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(x, y):
    if len(x) < 3:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else None


def _percentile(sorted_values, q):
    position = q * (len(sorted_values) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (position - low)


def bootstrap(n, statistic, resamples=RESAMPLES, seed=SEED):
    """95% percentile CI of statistic(indices) over session resamples."""
    rng = random.Random(seed)
    values = []
    for _ in range(resamples):
        value = statistic([rng.randrange(n) for _ in range(n)])
        if value is not None:
            values.append(value)
    if not values:
        return None, None
    values.sort()
    return _percentile(values, 0.025), _percentile(values, 0.975)


def _f(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ------------------------------------------------------------------ evaluation
# NSE full-day closures (equity/F&O), frozen 2026-11-06 from Upstox GET /v2/market/holidays
# (closed_exchanges contains NSE), before any outcome was read. The 8 Nov 2026 Muhurat
# session is a Sunday special session, not a regular trading day.
NSE_CLOSED = frozenset({
    "2026-01-15", "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03",
    "2026-04-14", "2026-05-01", "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02",
    "2026-10-20", "2026-11-10", "2026-11-24", "2026-12-25"})
CALENDAR_COVERED_TO = "2026-12-31"


def expected_previous_session(day):
    """The regular NSE session before `day` by the frozen calendar, or None beyond its cover."""
    if day > CALENDAR_COVERED_TO:
        return None
    current = datetime.strptime(day, "%Y-%m-%d").date() - timedelta(days=1)
    while current.weekday() >= 5 or current.isoformat() in NSE_CLOSED:
        current -= timedelta(days=1)
    return current.isoformat()


def cohort(rows, official):
    """The first SESSIONS rows by the registered eligibility only (timely row, complete session).

    The previous official close is resolved per session and never changes the sample. It is
    the close of the regular NSE session before the row's day by the frozen calendar, taken
    only if that session is in the store and complete. Otherwise it is None and the session's
    gap measures are reported unavailable (never an older close); its lean and open-to-close
    news values still count. The ledger's own prev_close is not used: a stale close in the
    brief is the brief's error and stays in its implied_open."""
    seen, out, counts = set(), [], {"rows": len(rows), "admitted": 0, "late": 0, "version": 0,
                                    "duplicate": 0, "no_official_session": 0,
                                    "previous_incomplete": 0, "previous_missing": 0}
    for row in sorted(rows, key=lambda r: r.get("day", "")):
        ok, reason = admitted(row)
        if not ok:
            counts[reason] += 1
            continue
        if row["day"] in seen:
            counts["duplicate"] += 1
            continue
        seen.add(row["day"])
        if official.get(row["day"]) is None:
            counts["no_official_session"] += 1      # holiday, incomplete, or bars not yet stored
            continue
        counts["admitted"] += 1
        if len(out) >= SESSIONS:
            continue
        prior = expected_previous_session(row["day"])
        prev_close = None
        if prior is None or prior not in official:
            counts["previous_missing"] += 1
        elif official[prior] is None:
            counts["previous_incomplete"] += 1
        else:
            prev_close = official[prior][1]
        out.append((row, official[row["day"]], prev_close))
    return out, counts


def evaluate(sample):
    gap_rows, gap_states, call_hits, call_n = [], {}, 0, 0
    lean_hits, lean_n, mixed, flats, ups = 0, 0, 0, 0, 0
    news_x, news_oc, news_gap, low_news = [], [], [], 0
    sources = {}
    for row, (open_, close), prev_close in sample:
        sources[row.get("sources_state") or ""] = sources.get(row.get("sources_state") or "", 0) + 1
        implied = _f(row.get("implied_open"))
        if prev_close is None:
            gap_states["PREVIOUS_CLOSE_UNAVAILABLE"] = gap_states.get("PREVIOUS_CLOSE_UNAVAILABLE", 0) + 1
        elif implied is None or row.get("gap_call") not in ("UP", "DOWN", "FLAT"):
            state = row.get("gap_state") or "UNAVAILABLE"
            gap_states[state] = gap_states.get(state, 0) + 1
        else:
            gap_rows.append((abs(implied - open_), abs(prev_close - open_)))
            gap_pct = (open_ - prev_close) / prev_close * 100
            actual = "UP" if gap_pct > GAP_THRESHOLD_PCT else "DOWN" if gap_pct < -GAP_THRESHOLD_PCT else "FLAT"
            call_n += 1
            call_hits += row["gap_call"] == actual
        lean = row.get("lean")
        if lean == "MIXED":
            mixed += 1
        elif lean in ("UP", "DOWN"):
            lean_n += 1
            if close == open_:
                flats += 1
            ups += close > open_
            lean_hits += (lean == "UP" and close > open_) or (lean == "DOWN" and close < open_)
        weight, score = _f(row.get("news_weight")), _f(row.get("news_score"))
        if weight is not None and weight >= NEWS_MIN_WEIGHT and score is not None:
            news_x.append(score)
            news_oc.append((close - open_) / open_)
            news_gap.append((open_ - prev_close) / prev_close if prev_close is not None else None)
        else:
            low_news += 1

    diffs = [g - n for g, n in gap_rows]
    gap_ci = bootstrap(len(diffs), lambda idx: sum(diffs[i] for i in idx) / len(idx)) if diffs else (None, None)
    lean_low, lean_high = wilson(lean_hits, lean_n)
    # A flat session is a miss for either lean, so it is neither an UP nor a DOWN day here.
    majority = max(ups, lean_n - ups - flats) / lean_n if lean_n else None

    def rho_ci(y):
        pairs = [(a, b) for a, b in zip(news_x, y) if b is not None]
        if len(pairs) < 3:
            return None, (None, None)
        xs, ys = [a for a, _ in pairs], [b for _, b in pairs]
        return spearman(xs, ys), bootstrap(len(xs), lambda idx: spearman([xs[i] for i in idx],
                                                                         [ys[i] for i in idx]))

    rho_oc, ci_oc = rho_ci(news_oc)
    rho_gap, ci_gap = rho_ci(news_gap)
    excludes_zero = lambda ci: ci[0] is not None and (ci[0] > 0 or ci[1] < 0)
    return {
        "sessions": len(sample),
        "gap": {"scored": len(diffs), "unavailable_by_state": gap_states,
                "mean_abs_error_implied": sum(g for g, _ in gap_rows) / len(gap_rows) if gap_rows else None,
                "mean_abs_error_naive": sum(n for _, n in gap_rows) / len(gap_rows) if gap_rows else None,
                "mean_difference": sum(diffs) / len(diffs) if diffs else None, "ci95": list(gap_ci),
                "gap_call_hits": call_hits, "gap_calls": call_n,
                "useful": gap_ci[1] is not None and gap_ci[1] < 0},
        "lean": {"scored": lean_n, "mixed": mixed, "hits": lean_hits, "flat_days": flats,
                 "hit_rate": lean_hits / lean_n if lean_n else None, "wilson95": [lean_low, lean_high],
                 "majority_rate": majority,
                 "useful": lean_low is not None and lean_low > 0.5 and lean_low > majority},
        "news": {"scored": len(news_x), "scored_gap": sum(v is not None for v in news_gap),
                 "below_weight": low_news,
                 "rho_open_to_close": rho_oc, "ci95_open_to_close": list(ci_oc),
                 "rho_gap": rho_gap, "ci95_gap": list(ci_gap),
                 "useful": excludes_zero(ci_oc) or excludes_zero(ci_gap)},
        "sources_state": sources,
    }


def verdict_lines(result):
    yes = lambda flag: "USEFUL" if flag else "no demonstrated value"
    return [f"Gap estimate: {yes(result['gap']['useful'])}",
            f"Lean: {yes(result['lean']['useful'])}",
            f"News: {yes(result['news']['useful'])}"]


# ------------------------------------------------------------------ release
def release(name, rows, ledger_path, official, out_dir):
    out_dir = Path(out_dir)
    if not name.replace("-", "").replace("_", "").isalnum():
        raise SystemExit("Release name: letters, digits, '-' and '_' only.")
    sample, counts = cohort(rows, official)
    if len(sample) < SESSIONS:
        raise SystemExit(f"Refused: {len(sample)} of {SESSIONS} sessions admitted; the evaluation is still blind.")
    claim_path = out_dir / CLAIM
    if claim_path.exists():
        raise SystemExit(f"Refused: the registered evaluation was already claimed ({claim_path.read_text(encoding='utf-8').strip()}).")
    # One fixed, exclusive claim BEFORE anything is computed: a second invocation of any name,
    # concurrent or after a crash, finds it and refuses. A claim without a result is not
    # retried automatically; the owner investigates (the registration allows one release).
    claimed_at = datetime.now().astimezone().isoformat()
    ledger_sha = sha256_file(ledger_path)
    claim = canonical_json({"release": name, "claimed_at": claimed_at, "ledger_sha256": ledger_sha})
    try:
        if not write_once(claim_path, claim):
            raise SystemExit("Refused: the registered evaluation was already claimed.")
    except EvidenceCollision:
        raise SystemExit("Refused: the registered evaluation was already claimed by another release.")
    result = evaluate(sample)
    record = {"release": name, "claimed_at": claimed_at, "claim_sha256": sha256_file(claim_path),
              "cohort_version": COHORT_VERSION, "days": [r["day"] for r, _, _ in sample],
              "ledger_sha256": ledger_sha, "counts": counts, "result": result,
              "verdict": verdict_lines(result)}
    write_once(out_dir / f"{name}.json", canonical_json(record))
    append_line(out_dir / "releases.jsonl", {"release": name, "claimed_at": claimed_at,
                                             "ledger_sha256": ledger_sha, "sessions": len(sample)})
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--release", metavar="NAME", help="run the one registered evaluation (needs 30 sessions)")
    parser.add_argument("--ledger", help="cohort ledger (default: research dir/morning_brief/ledger_lean_v2.csv)")
    parser.add_argument("--history", default=str(HISTORY_DIR))
    args = parser.parse_args(argv)
    if args.ledger:
        ledger_path = Path(args.ledger)
    else:
        from app.config.settings import load_settings
        ledger_path = load_settings().storage.research_path() / "morning_brief" / "ledger_lean_v2.csv"
    rows = ledger(ledger_path)
    official = sessions(official_bars(args.history))
    if args.release:
        record = release(args.release, rows, ledger_path, official, ledger_path.parent / "evaluation")
        print(json.dumps(record["result"], indent=2, default=str))
        print("\n".join(record["verdict"]))
        return 0
    sample, counts = cohort(rows, official)
    # Counts only: nothing in this output depends on an outcome.
    print(f"Brief evaluation ({COHORT_VERSION}): BLIND until {SESSIONS} sessions.")
    print(f"  ledger rows {counts['rows']}; admitted with official bars {counts['admitted']}; "
          f"awaiting official bars or holiday {counts['no_official_session']}; late {counts['late']}; "
          f"other version {counts['version']}; duplicate {counts['duplicate']}; "
          f"previous session incomplete {counts['previous_incomplete']}; "
          f"previous session missing {counts['previous_missing']}")
    print(f"  sessions toward the evaluation: {len(sample)}/{SESSIONS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
