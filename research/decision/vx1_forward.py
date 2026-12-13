"""VX1-F version 1: forward-only volatility-regime forecast logging (OBSERVATIONAL).

Owner approval 2026-10-20 for an initial 20 eligible sessions. Frozen protocol:
docs/VX1_FORWARD_LOGGING_STATUS.md and the STRATEGY_LAB pre-registration of 2026-10-21.
It never trades, never feeds the engine, the AI, alerts or the brief, and reads only files.

Implementation impl-2 (2026-10-21, Codex audit CM03-CM05/CM10, frozen before the first
forward record). The feature, cut points, base rates and verdict rule are unchanged.

Live step (the watcher calls it every poll, 10:20-14:14 IST on session days):
* For each 5m decision bar starting 10:15..14:05 that has closed, exactly one record is
  committed: a FORECAST written within REALTIME_SECONDS of the bar close, or an ABSTAIN
  with its reason. A bar first seen later than that is ABSTAIN MISSED_REALTIME_WINDOW:
  forecasts are never back-filled.
* Commit = exclusive creation of records/<day>/<HHMM>.json (write-once, fsync'd, atomic).
  A second writer for the same slot fails; a crash leaves no partial record. The
  forecasts.jsonl journal is a copy for reading; the claim files are authoritative.
* Forecasts are written only while the dependency manifest frozen by --freeze matches
  the running code (else ABSTAIN MANIFEST_NOT_FROZEN / MANIFEST_MISMATCH).
* X = RV/IV exactly as VX1 (research/regime_study.vx1_rows): RV = RMS of the last 12
  5m log returns of closed engine bars; IV = VIX/100/sqrt(252*75). One deviation, frozen
  here: IV uses the engine's VIX snapshot at the decision (live), not the 5m VIX bar close.
  Inputs must be finite, closed NIFTY bars, VIX at most VIX_MAX_AGE_SECONDS old, and the
  snapshot's as-of at or before the writing clock.

Outcomes (post-session, --score): each admitted, matured forecast is BOUND to a write-once
outcome snapshot of the official 5m closes (exact 75-bar 09:15-15:25 +05:30 grid) by hash.
No hit, move or Brier value is computed or stored before the verdict (blind). --status
prints counts only. --evaluate is refused before 20 eligible sessions, needs a named
release (--released-by), is journalled, and runs once.
Sessions before FORWARD_START (exposed October data) are refused, never relabelled.
"""

import argparse
import csv
import hashlib
import json
import math
import random
import sys
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.utils.evidence_guard import (  # noqa: E402
    EvidenceCollision, append_line, canonical_json, read_jsonl, sha256_bytes, sha256_file, write_once)

ROOT = Path(__file__).resolve().parents[2]
PROTOCOL = "VX1-F-1"
IMPLEMENTATION = "impl-2-2026-10-21"
FORWARD_START = "2026-10-21"                 # first session after approval; earlier days are exposed
DECISION_FROM, DECISION_UNTIL = dtime(10, 15), dtime(14, 5)
LOOK, AHEAD = 12, 12                         # 5m bars: 60 min of returns; 60 min ahead
CUTS = (0.402, 0.576)                        # IS tercile cut points (regime_study_is.txt)
BASE_RATE_9 = (0.735, 0.775, 0.816)          # IS fit-period P(|move60| >= 9) by tercile
CLIMATOLOGY_9 = 0.775                        # frozen reference for Brier skill
HURDLE_PTS = 9.0
REALTIME_SECONDS = 180                       # forecast must be written within 3 min of bar close
SNAPSHOT_MAX_LAG = 180                       # decision inputs at most 3 min after bar close
VIX_MAX_AGE_SECONDS = 300.0                  # = the engine's own VIX freshness budget
ELIGIBLE_MIN_FORECASTS = 24                  # bound forecasts of 47 decision bars
SESSIONS_REQUIRED = 20
MIN_PER_TERCILE = 30                         # else the verdict is INCONCLUSIVE, not PASS/FAIL
REPS, SEED = 10_000, 20261021
NIFTY = "NSE_INDEX|Nifty 50"
IST_OFFSET = timedelta(hours=5, minutes=30)
OUT_DIR = ROOT / "data" / "research" / "vx1_forward"
CODE_SHA = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
# Everything that can change what a forecast record contains or how it is admitted.
DEPENDENCIES = ("research/decision/vx1_forward.py", "research/decision/option_execution.py",
                "research/decision/snapshot.py", "app/utils/evidence_guard.py",
                "app/replay/recorded_inputs.py", "app/replay/replay_engine.py",
                "app/storage/csv_store.py", "research/download_history.py")


def tercile(x):
    return 0 if x < CUTS[0] else 2 if x >= CUTS[1] else 1


def slots(day):
    t = datetime.combine(day, DECISION_FROM)
    while t.time() <= DECISION_UNTIL:
        yield t.strftime("%H:%M")
        t += timedelta(minutes=5)


def _read(path):
    """Parsed JSON lines; torn or unparseable lines are skipped (and counted elsewhere)."""
    return read_jsonl(path)[0]


def _finite(*values):
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values)


def _dt(text):
    try:
        out = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return out if out.tzinfo is not None else None


def forecast_id(day, slot):
    return hashlib.sha256(f"{PROTOCOL}|{day}|{slot}".encode()).hexdigest()[:20]


def record_hash(record):
    """SHA-256 of the canonical record; None if it holds a non-JSON value (e.g. NaN)."""
    try:
        return sha256_bytes(canonical_json({k: v for k, v in record.items() if k != "record_hash"}))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ frozen manifest
_DEPENDENCY_CACHE: dict = {}


def dependency_hashes():
    if not _DEPENDENCY_CACHE:
        for rel in DEPENDENCIES:
            path = ROOT / rel
            _DEPENDENCY_CACHE[rel] = sha256_file(path) if path.exists() else "MISSING"
    return dict(_DEPENDENCY_CACHE)


def manifest_body():
    return {"protocol": PROTOCOL, "implementation": IMPLEMENTATION, "forward_start": FORWARD_START,
            "constants": {"cuts": CUTS, "base_rate_9": BASE_RATE_9, "climatology_9": CLIMATOLOGY_9,
                          "hurdle_pts": HURDLE_PTS, "look": LOOK, "ahead": AHEAD,
                          "decision_window": [DECISION_FROM.isoformat(), DECISION_UNTIL.isoformat()],
                          "realtime_seconds": REALTIME_SECONDS, "snapshot_max_lag": SNAPSHOT_MAX_LAG,
                          "vix_max_age_seconds": VIX_MAX_AGE_SECONDS,
                          "eligible_min_forecasts": ELIGIBLE_MIN_FORECASTS,
                          "sessions_required": SESSIONS_REQUIRED, "min_per_tercile": MIN_PER_TERCILE,
                          "reps": REPS, "seed": SEED},
            "dependencies": dependency_hashes()}


def manifest_digest(body=None):
    return sha256_bytes(canonical_json(body or manifest_body()))


def load_manifest(out_dir=OUT_DIR):
    path = Path(out_dir) / "manifest.json"
    try:
        frozen = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if manifest_digest(frozen.get("body") or {}) != frozen.get("digest"):
        return None                                  # altered manifest: treated as absent
    return frozen


def freeze(out_dir=OUT_DIR, now=None):
    """Write the dependency manifest once. An existing manifest is never replaced."""
    existing = load_manifest(out_dir)
    body = manifest_body()
    digest = manifest_digest(body)
    if existing is not None:
        if existing["digest"] != digest:
            raise EvidenceCollision("a different VX1-F manifest is already frozen; not replaced")
        return existing
    frozen = {"digest": digest, "body": body,
              "frozen_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
    write_once(Path(out_dir) / "manifest.json", json.dumps(frozen, indent=1, sort_keys=True).encode("utf-8"))
    return frozen


# ------------------------------------------------------------------ live forecast
def compute(snapshot_inputs, slot, lot_size, settings):
    """(record fields, None) for a forecast, or (None, reason) to abstain. Pure.

    `settings` is the configuration recorded with the engine cycle (used only for the
    reported hurdle); None skips the hurdle."""
    from research.decision.option_execution import buy_hurdle, check_quote
    inputs = snapshot_inputs
    if inputs.now is None or inputs.now.tzinfo is None:
        return None, "SNAPSHOT_INVALID_NO_ASOF"
    bars = sorted((c for c in inputs.closed_candles if c.interval_minutes == 5), key=lambda c: c.start)
    idx = next((i for i, c in enumerate(bars) if c.start.strftime("%H:%M") == slot
                and c.start.date() == inputs.now.date()), None)
    if idx is None:
        return None, "BAR_NOT_IN_SNAPSHOT"
    bar = bars[idx]
    closes_at = bar.start + timedelta(minutes=5)
    lag = (inputs.now - closes_at).total_seconds()
    if not 0 <= lag <= SNAPSHOT_MAX_LAG:
        return None, f"SNAPSHOT_LAG_{lag:.0f}S"
    window = bars[idx - LOOK:idx + 1] if idx >= LOOK else []
    if len(window) != LOOK + 1 or any((b.start - a.start) != timedelta(minutes=5)
                                      for a, b in zip(window, window[1:])):
        return None, "FEWER_THAN_13_CONTIGUOUS_BARS"
    for b in window:
        if (getattr(b, "instrument_key", NIFTY) != NIFTY or not getattr(b, "closed", True)
                or b.start + timedelta(minutes=5) > inputs.now
                or not _finite(b.open, b.high, b.low, b.close) or min(b.open, b.high, b.low, b.close) <= 0):
            return None, "BAR_INVALID"
    if inputs.vix is None:
        return None, "VIX_MISSING"
    if not _finite(inputs.vix) or not inputs.vix > 0:
        return None, "VIX_INVALID"
    health = getattr(inputs, "health", None)
    vix_age = getattr(health, "vix_age_seconds", None)
    if not _finite(vix_age) or not 0 <= vix_age <= VIX_MAX_AGE_SECONDS:
        return None, "VIX_STALE_OR_AGE_UNKNOWN"
    iv = inputs.vix / 100 / math.sqrt(252 * 75)
    rets = [math.log(b.close / a.close) for a, b in zip(window, window[1:])]
    rv = math.sqrt(sum(r * r for r in rets) / LOOK)
    x = rv / iv
    if not _finite(rv, iv, x):
        return None, "FEATURE_NONFINITE"
    t = tercile(x)
    hurdle, legs = None, {}
    chain = inputs.option_chain
    if settings is not None and chain is not None and chain.strikes and inputs.spot:
        atm = min(chain.strikes, key=lambda s: abs(s.strike - inputs.spot))
        points = []
        for side, leg in (("CE", atm.call), ("PE", atm.put)):
            q = check_quote(leg, chain.fetched_at, inputs.now, settings.feed.option_chain_stale_seconds,
                            settings.risk.max_acceptable_spread_percent)
            h = buy_hurdle(q, lot_size, 60, settings)
            pts = h.underlying_points if _finite(h.underlying_points) else None
            legs[side] = {"quote": q.status, "hurdle_pts": pts, "status": h.status}
            if h.status == "OK" and pts is not None:
                points.append(pts)
        hurdle = sum(points) / len(points) if points else None
        legs["strike"] = atm.strike
    return {"bar_start": bar.start.isoformat(), "bar_close": bar.close, "decision_at": closes_at.isoformat(),
            "as_of": inputs.now.isoformat(), "due_at": (closes_at + timedelta(minutes=60)).isoformat(),
            "rv": rv, "iv_per_bar": iv, "vix": inputs.vix, "vix_age_seconds": vix_age, "x": x, "tercile": t,
            "p_move_ge_9": BASE_RATE_9[t], "hurdle_60m_pts": hurdle, "hurdle_legs": legs,
            "window": [[b.start.isoformat(), b.close] for b in window]}, None


def latest_snapshot(settings, day, until):
    """The last recorded engine cycle written at or before `until` (one decode):
    ((inputs, lot_size, snapshot_id, recorded_settings, row_time), None) or (None, reason)."""
    from app.replay.recorded_inputs import decode
    from app.replay.replay_engine import load_candles
    from app.storage.csv_store import CsvStore
    from research.decision.snapshot import LookAheadError, check_no_lookahead
    csv.field_size_limit(10**9)                      # one cycle's JSON exceeds the 128 KB default
    store = CsvStore(settings, day)
    rows = [r for r in store.read("decision_inputs.csv") if (r.get("timestamp") or "") <= until.isoformat()]
    if not rows:
        return None, "NO_RECORDED_CYCLE"
    text = rows[-1].get("input_json") or ""
    try:
        inputs, saved, lot_size, _, _ = decode(text, settings, load_candles(store, 5))
        check_no_lookahead(inputs)
    except (LookAheadError, KeyError, ValueError) as error:
        return None, f"SNAPSHOT_INVALID_{type(error).__name__}"
    row_time = _dt(rows[-1].get("timestamp"))
    return (inputs, lot_size, hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], saved, row_time), None


TRANSIENT = ("BAR_NOT_IN_SNAPSHOT", "NO_RECORDED_CYCLE")   # engine cycle not written yet: retry
_last_reason: dict = {}


def _claim_path(out_dir, day, slot):
    return Path(out_dir) / "records" / day / f"{slot.replace(':', '')}.json"


def commit(out_dir, record):
    """Exclusive, durable commit of one slot. Returns False if the slot already has a record."""
    digest = record_hash(record)
    if digest is None:                               # never commit a non-finite value
        keep = ("protocol", "implementation", "code_sha", "manifest_digest", "forecast_id", "day", "slot",
                "created_at", "observational")
        record = dict({k: record[k] for k in keep if k in record}, status="ABSTAIN", reason="NONFINITE_RECORD")
        digest = record_hash(record)
    record = dict(record, record_hash=digest)
    data = json.dumps(record, sort_keys=True).encode("utf-8")
    try:
        if not write_once(_claim_path(out_dir, record["day"], record["slot"]), data):
            return False
    except EvidenceCollision:
        return False                                 # another writer committed this slot first
    append_line(Path(out_dir) / "forecasts.jsonl", record)
    return True


def committed(out_dir, day=None):
    """{(day, slot): record} from the claim files, and [(path, reason)] for unreadable ones."""
    root = Path(out_dir) / "records"
    out, bad = {}, []
    for path in sorted(root.glob(f"{day or '*'}/*.json")) if root.exists() else []:
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
            out[(r["day"], r["slot"])] = r
        except (OSError, ValueError, KeyError, TypeError):
            bad.append((str(path), "UNREADABLE_CLAIM"))
    return out, bad


def _manifest_state(out_dir):
    frozen = load_manifest(out_dir)
    if frozen is None:
        return None, "MANIFEST_NOT_FROZEN"
    if frozen["digest"] != manifest_digest():
        return None, "MANIFEST_MISMATCH"
    return frozen["digest"], None


def step(settings, now, out_dir=OUT_DIR, snapshot_fn=latest_snapshot):
    """Commit one record per decision bar that has closed and has none yet. Returns the count.

    Within the real-time window a bar the engine has not recorded yet is retried on the
    next poll; once the window passes it is an ABSTAIN with the last reason seen."""
    day = now.date()
    if day.isoformat() < FORWARD_START or now.weekday() >= 5:
        return 0
    if not (settings.storage.data_path() / day.isoformat() / "decision_inputs.csv").exists():
        return 0                                     # no engine session today (holiday / not started)
    done = {slot for (_, slot) in committed(out_dir, day.isoformat())[0]}
    digest, manifest_problem = _manifest_state(out_dir)
    written, snap = 0, None
    for slot in slots(day):
        closes_at = datetime.combine(day, dtime.fromisoformat(slot), now.tzinfo) + timedelta(minutes=5)
        if slot in done or closes_at > now:
            continue
        base = {"protocol": PROTOCOL, "implementation": IMPLEMENTATION, "code_sha": CODE_SHA,
                "manifest_digest": digest, "forecast_id": forecast_id(day.isoformat(), slot),
                "day": day.isoformat(), "slot": slot,
                "created_at": now.isoformat(), "observational": True}   # full precision: as_of <= created_at
        key = (day.isoformat(), slot)
        if (now - closes_at).total_seconds() > REALTIME_SECONDS:
            record = dict(base, status="ABSTAIN", reason="MISSED_REALTIME_WINDOW",
                          last_reason=_last_reason.pop(key, None))
        elif manifest_problem:
            record = dict(base, status="ABSTAIN", reason=manifest_problem)
        else:
            if snap is None:
                snap = snapshot_fn(settings, day, now)
            found, why = snap
            fields, sid, extra = None, None, {}
            if found is not None:
                inputs, lot_size, sid = found[:3]
                recorded = found[3] if len(found) > 3 else None
                row_time = found[4] if len(found) > 4 else None
                if inputs.now is None or inputs.now > now:
                    why = "SNAPSHOT_FROM_FUTURE"     # as-of later than the writing clock
                elif row_time is not None and not inputs.now <= row_time <= now:
                    why = "SNAPSHOT_ROW_TIME_INVALID"
                else:
                    fields, why = compute(inputs, slot, lot_size, recorded)
                    if recorded is not None:
                        extra = {"hurdle_settings": {
                            "option_chain_stale_seconds": recorded.feed.option_chain_stale_seconds,
                            "max_acceptable_spread_percent": recorded.risk.max_acceptable_spread_percent}}
            if fields is None and why in TRANSIENT:
                _last_reason[key] = why
                continue                              # the engine has not recorded this bar yet
            record = (dict(base, status="FORECAST", snapshot_id=sid, **fields, **extra) if fields
                      else dict(base, status="ABSTAIN", reason=why, snapshot_id=sid))
        if commit(out_dir, record):
            written += 1
    return written


# ------------------------------------------------------------------ admission (shared)
def admit(record, digest):
    """None if `record` is an admissible FORECAST of the registered experiment, else the reason."""
    digest_now = record_hash(record)
    if digest_now is None or record.get("record_hash") != digest_now:
        return "HASH_MISMATCH"
    if record.get("protocol") != PROTOCOL or record.get("implementation") != IMPLEMENTATION:
        return "WRONG_PROTOCOL"
    if digest is None or record.get("manifest_digest") != digest:
        return "WRONG_MANIFEST"
    day, slot = record.get("day") or "", record.get("slot") or ""
    try:
        session = date.fromisoformat(day)
    except ValueError:
        return "BAD_DAY"
    if day < FORWARD_START:
        return "EXPOSED_DAY"
    if session.weekday() >= 5 or slot not in set(slots(session)):
        return "NOT_A_DECISION_SLOT"
    if record.get("forecast_id") != forecast_id(day, slot):
        return "BAD_FORECAST_ID"
    if record.get("status") != "FORECAST":
        return "NOT_A_FORECAST"
    start, decision, as_of = _dt(record.get("bar_start")), _dt(record.get("decision_at")), _dt(record.get("as_of"))
    created, due = _dt(record.get("created_at")), _dt(record.get("due_at"))
    if None in (start, decision, as_of, created, due):
        return "BAD_TIMESTAMP"
    if start.utcoffset() != IST_OFFSET or start.isoformat() != f"{day}T{slot}:00+05:30":
        return "BAD_BAR_START"
    if decision != start + timedelta(minutes=5) or due != decision + timedelta(minutes=5 * AHEAD):
        return "BAD_HORIZON"
    if not decision <= as_of <= created < due:
        return "TIME_ORDER"                          # as_of <= created_at < due_at
    if (created - decision).total_seconds() > REALTIME_SECONDS:
        return "NOT_REAL_TIME"
    t = record.get("tercile")
    if (not _finite(record.get("x"), record.get("iv_per_bar"), record.get("bar_close"), record.get("vix"))
            or record["iv_per_bar"] <= 0 or t not in (0, 1, 2) or tercile(record["x"]) != t
            or record.get("p_move_ge_9") != BASE_RATE_9[t]):
        return "BAD_VALUES"
    return None


def classify(out_dir=OUT_DIR):
    """(admitted forecasts {forecast_id: record}, abstentions [record], rejected [(key, reason)])."""
    frozen = load_manifest(out_dir)
    digest = frozen["digest"] if frozen else None
    records, bad = committed(out_dir)
    admitted, abstained, rejected = {}, [], list(bad)
    claimed = {r.get("record_hash") for r in records.values()}
    for r in records.values():
        if r.get("status") == "ABSTAIN" and r.get("record_hash") == record_hash(r):
            abstained.append(r)
            continue
        why = admit(r, digest)
        if why is None:
            admitted[r["forecast_id"]] = r
        else:
            rejected.append((f"{r.get('day')}|{r.get('slot')}", why))
    journal, torn = read_jsonl(Path(out_dir) / "forecasts.jsonl")
    for r in journal:
        if r.get("record_hash") not in claimed:      # never committed through a claim
            rejected.append((f"{r.get('day')}|{r.get('slot')}", "NO_COMMIT_CLAIM"))
    rejected += [("forecasts.jsonl", "TORN_LINE")] * torn
    return admitted, abstained, rejected


# ------------------------------------------------------------------ outcomes (blind)
def _grid(day):
    t = datetime.fromisoformat(f"{day}T09:15:00+05:30")
    return [(t + timedelta(minutes=5 * i)).isoformat() for i in range(75)]


def _day_closes(path, day):
    """{HH:MM: close} if `path` holds exactly the 75-bar regular-session grid of `day`, else None."""
    expected, found = set(_grid(day)), {}
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                stamp = _dt(r.get("timestamp"))
                if stamp is None or stamp.utcoffset() != IST_OFFSET or stamp.date().isoformat() != day:
                    continue
                if not "09:15" <= stamp.strftime("%H:%M") <= "15:25":
                    continue                          # e.g. the broker's post-close 15:30 bar
                key = stamp.isoformat()
                close = float(r["close"])
                if key not in expected or key in found or not math.isfinite(close) or close <= 0:
                    return None
                found[key] = close
    except (OSError, KeyError, ValueError):
        return None
    if set(found) != expected:
        return None
    return {k[11:16]: v for k, v in sorted(found.items())}


def official_sources(day, history_dir=None):
    from research.download_history import HISTORY_DIR, staged_index_files
    base = Path(history_dir or HISTORY_DIR)
    canonical = base / "index" / f"NIFTY_5m_{day[:7]}.csv"
    return staged_index_files("NIFTY", day[:7], base) + ([canonical] if canonical.exists() else [])


def official_closes(day, history_dir=None):
    """The validated official closes of `day` ({} if no complete, consistent source)."""
    found = _official(day, history_dir)
    return found[0] if found and found != "CONFLICT" else {}


def _official(day, history_dir=None):
    valid = [(closes, path) for path in official_sources(day, history_dir)
             if (closes := _day_closes(path, day)) is not None]
    if not valid:
        return None
    if any(c != valid[0][0] for c, _ in valid[1:]):
        return "CONFLICT"                             # sources disagree: fail closed
    return valid[0]


def outcome_snapshot(out_dir, day, history_dir=None, now=None):
    """(snapshot, sha256) of the write-once outcome file for `day`, capturing it if needed."""
    path = Path(out_dir) / "outcomes" / f"{day}.json"
    if not path.exists():
        found = _official(day, history_dir)
        if found is None:
            return None
        if found == "CONFLICT":
            append_line(Path(out_dir) / "outcome_conflicts.jsonl",
                        {"day": day, "at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
                         "sources": [str(p) for p in official_sources(day, history_dir)]})
            return None
        closes, source = found
        snap = {"day": day, "instrument": NIFTY, "grid": "09:15-15:25 5m +05:30 (75 bars)", "closes": closes,
                "source": Path(source).name, "source_sha256": sha256_file(source),
                "captured_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
        try:
            write_once(path, json.dumps(snap, sort_keys=True).encode("utf-8"))
        except EvidenceCollision:
            pass                                      # another scorer captured it first: use that one
    data = path.read_bytes()
    try:
        snap = json.loads(data)
    except ValueError:
        return None
    if snap.get("day") != day or set(snap.get("closes") or {}) != {k[11:16] for k in _grid(day)}:
        return None
    return snap, sha256_bytes(data)


def score(out_dir=OUT_DIR, history_dir=None, now=None):
    """Bind admitted, matured forecasts to their outcome snapshot (append-only). Computes
    no outcome statistic. Returns the number of new bindings."""
    now = now or datetime.now(timezone.utc)
    admitted, _, rejected = classify(out_dir)
    _quarantine(out_dir, rejected, now)
    bindings = Path(out_dir) / "bindings.jsonl"
    bound = {b.get("forecast_id") for b in _read(bindings)}
    added = 0
    for fid, f in sorted(admitted.items(), key=lambda kv: (kv[1]["day"], kv[1]["slot"])):
        if fid in bound or now < _dt(f["due_at"]):
            continue                                  # already bound / not matured
        snap = outcome_snapshot(out_dir, f["day"], history_dir, now)
        if snap is None:
            continue                                  # no complete, consistent official bars yet
        append_line(bindings, {"forecast_id": fid, "record_hash": f["record_hash"], "day": f["day"],
                               "slot": f["slot"], "outcome_sha256": snap[1],
                               "manifest_digest": f["manifest_digest"],
                               "bound_at": now.isoformat(timespec="seconds")})
        bound.add(fid)
        added += 1
    return added


def _quarantine(out_dir, rejected, now):
    path = Path(out_dir) / "quarantine.jsonl"
    seen = {(q.get("key"), q.get("reason")) for q in _read(path)}
    for key, reason in rejected:
        if (key, reason) not in seen:
            append_line(path, {"key": key, "reason": reason, "at": now.isoformat(timespec="seconds")})
            seen.add((key, reason))


def _valid_bindings(out_dir, admitted):
    """{day: {forecast_id: (forecast, outcome snapshot)}} for bindings that still verify."""
    out, snaps = {}, {}
    for b in _read(Path(out_dir) / "bindings.jsonl"):
        f = admitted.get(b.get("forecast_id"))
        if f is None or b.get("record_hash") != f["record_hash"]:
            continue
        day = f["day"]
        if day not in snaps:
            path = Path(out_dir) / "outcomes" / f"{day}.json"
            try:
                snaps[day] = (json.loads(path.read_bytes()), sha256_file(path))
            except (OSError, ValueError):
                snaps[day] = None
        if snaps[day] is None or snaps[day][1] != b.get("outcome_sha256"):
            continue
        out.setdefault(day, {})[f["forecast_id"]] = (f, snaps[day][0])
    return out


def eligible_sessions(out_dir=OUT_DIR, history_dir=None):
    """Forward days with at least 24 unique, admitted, matured and bound forecasts."""
    admitted, _, _ = classify(out_dir)
    per_day = _valid_bindings(out_dir, admitted)
    return sorted(d for d, rows in per_day.items() if d >= FORWARD_START and len(rows) >= ELIGIBLE_MIN_FORECASTS)


def status(out_dir=OUT_DIR, history_dir=None):
    """Counts only. Outcomes stay blind until the evaluation."""
    admitted, abstained, rejected = classify(out_dir)
    reasons, quarantined = {}, {}
    for r in abstained:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    for _, why in rejected:
        quarantined[why] = quarantined.get(why, 0) + 1
    frozen = load_manifest(out_dir)
    return {"protocol": PROTOCOL, "implementation": IMPLEMENTATION,
            "manifest": (frozen["digest"][:16] if frozen else None),
            "manifest_matches_code": bool(frozen and frozen["digest"] == manifest_digest()),
            "forecasts": len(admitted), "abstentions": reasons, "quarantined": quarantined,
            "days_logged": sorted({r["day"] for r in list(admitted.values()) + abstained}),
            "bound": len(_read(Path(out_dir) / "bindings.jsonl")),
            "eligible_sessions": len(eligible_sessions(out_dir, history_dir)),
            "required": SESSIONS_REQUIRED, "verdict_written": (Path(out_dir) / "verdict.json").exists()}


def _outcome(f, closes):
    """Outcome of one forecast. Called only by evaluate()."""
    later = (datetime.fromisoformat(f["bar_start"]) + timedelta(minutes=5 * AHEAD)).strftime("%H:%M")
    c0, c1 = closes[f["slot"]], closes[later]
    move = c1 - c0
    hit9 = abs(move) >= HURDLE_PTS
    return {"day": f["day"], "tercile": f["tercile"], "move": move, "hit_9": hit9,
            "brier_9": (f["p_move_ge_9"] - hit9) ** 2,
            "hit_hurdle": None if f.get("hurdle_60m_pts") is None else abs(move) >= f["hurdle_60m_pts"],
            "live_minus_official_close": f["bar_close"] - c0}


def evaluate(out_dir=OUT_DIR, history_dir=None, now=None, released_by=None):
    """The pre-registered verdict, once, on the first 20 eligible sessions, after a
    named and journalled release."""
    out_dir = Path(out_dir)
    now = now or datetime.now(timezone.utc)
    verdict_path = out_dir / "verdict.json"
    if verdict_path.exists() or (out_dir / "release.json").exists():
        raise RuntimeError("verdict already released; VX1-F-1 is evaluated once")
    days = eligible_sessions(out_dir, history_dir)[:SESSIONS_REQUIRED]
    if len(days) < SESSIONS_REQUIRED:
        raise RuntimeError(f"{len(days)} eligible sessions; {SESSIONS_REQUIRED} required")
    if not released_by:
        raise RuntimeError("an evaluation release must be named (--released-by)")
    release = {"study": PROTOCOL, "implementation": IMPLEMENTATION, "released_by": released_by,
               "released_at": now.isoformat(timespec="seconds"), "sessions": days,
               "manifest_digest": load_manifest(out_dir)["digest"], "code_sha": CODE_SHA}
    try:
        write_once(out_dir / "release.json", json.dumps(release, sort_keys=True).encode("utf-8"))
    except EvidenceCollision:
        raise RuntimeError("verdict already released; VX1-F-1 is evaluated once") from None
    append_line(out_dir / "access_ledger.jsonl", {"event": "OUTCOMES_READ_FOR_VERDICT", "by": released_by,
                                                  "at": release["released_at"], "study": PROTOCOL})
    admitted, _, _ = classify(out_dir)
    per_day = _valid_bindings(out_dir, admitted)
    by_day = {d: [_outcome(f, snap["closes"]) for f, snap in per_day[d].values()] for d in days}
    rows = [s for d in days for s in by_day[d]]

    def gap(sample):
        top = [s["hit_9"] for s in sample if s["tercile"] == 2]
        bottom = [s["hit_9"] for s in sample if s["tercile"] == 0]
        return sum(top) / len(top) - sum(bottom) / len(bottom)
    counts = {t: sum(s["tercile"] == t for s in rows) for t in range(3)}
    result = {"protocol": PROTOCOL, "implementation": IMPLEMENTATION, "sessions": days, "forecasts": len(rows),
              "tercile_counts": counts, "released_by": released_by,
              "evaluated_at": now.isoformat(timespec="seconds")}
    if min(counts[0], counts[2]) < MIN_PER_TERCILE:
        # Frozen before any forward data: Oct 2026 bars sat mostly in the top tercile.
        result.update(verdict="INCONCLUSIVE",
                      reason=f"fewer than {MIN_PER_TERCILE} forecasts in the top or bottom tercile")
    else:
        rng, sims = random.Random(SEED), []
        for _ in range(REPS):
            sample = [s for d in rng.choices(days, k=len(days)) for s in by_day[d]]
            try:
                sims.append(gap(sample))
            except ZeroDivisionError:
                continue
        sims.sort()
        value, low = gap(rows), sims[int(0.025 * len(sims))]
        brier = sum(s["brier_9"] for s in rows) / len(rows)
        clim = sum((CLIMATOLOGY_9 - s["hit_9"]) ** 2 for s in rows) / len(rows)
        skill = 1 - brier / clim
        result.update(top_minus_bottom_hit9=value, bootstrap_low_95=low, brier=brier, brier_climatology=clim,
                      brier_skill=skill, verdict="PASS" if value > 0 and low > 0 and skill > 0 else "FAIL",
                      note="Observational forecaster only; a PASS changes no trading behaviour.")
    write_once(verdict_path, json.dumps(result, indent=1, sort_keys=True).encode("utf-8"))
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--freeze", action="store_true", help="write the dependency manifest (once)")
    group.add_argument("--score", action="store_true")
    group.add_argument("--status", action="store_true")
    group.add_argument("--evaluate", action="store_true")
    parser.add_argument("--released-by", default=None)
    args = parser.parse_args(argv)
    if args.freeze:
        print(json.dumps({"digest": freeze()["digest"]}, indent=1))
    elif args.score:
        print(f"bound {score()} matured forecasts to outcome snapshots (no outcome statistics computed)")
    elif args.status:
        print(json.dumps(status(), indent=1))
    else:
        try:
            print(json.dumps(evaluate(released_by=args.released_by), indent=1))
        except RuntimeError as error:
            print(f"refused: {error}")
            return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
