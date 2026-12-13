"""Nightly strategy-factory cycle (watcher post-session job `factory`).

1. Invent: the configured AI model proposes new strategy specs from the fixed
   vocabulary, told what already failed (in-sample results only; out-of-sample
   results are never shown to it). Codex (research.codex_bridge, read-only)
   proposes a second batch from the same brief, for ideas from a different
   model. If neither returns anything valid, a seeded grammar sampler proposes.
2. Critic: invalid specs, exact duplicates and families with 3 tested variants
   are rejected without a test.
3. In-sample test on real option prices; the pass bar tightens with every counted
   attempt k: alpha_k = 0.05 * 6 / (pi^2 k^2), whose sum over all attempts is 0.05
   (30 Oct; 0.05/k was not summable). Ideas are still chosen adaptively, so a pass
   is evidence for review, not proof.
4. Out-of-sample: run ONCE per spec, only after an in-sample pass. An OOS_RESERVED
   record is fsync'd before the run (30 Oct), so a crash or failed write afterwards
   can never allow a second run of the same spec; one writer at a time (lock file).
5. Both passed -> FORWARD_PENDING (next: forward shadow on live sessions,
   then promotion into paper). Report only: never changes the engine.

Registry (append-only): research/reports/factory/registry.jsonl

    python -m research.factory.run --day 2026-10-28 [--count 4] [--no-ai] [--codex 2 | --no-codex]
"""

import argparse
import json
import os
import random
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

from app.utils.session_lock import SessionLock
from research import codex_bridge
from research.factory import execute, spec as sp

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "research" / "reports" / "factory"
FAMILY_LIMIT = 3
SHOWN_HISTORY = 40
CODEX_COUNT, CODEX_TIMEOUT = 2, 300            # watcher job limit is 900 s for the whole cycle


class FactoryBusy(RuntimeError):
    pass

LESSONS = """Already established on this data (do not resubmit these ideas unchanged):
- Buying weekly NIFTY options costs about 4-8 index points per position (spread, fees, theta over
  15-60 minutes); index moves smaller than about 10 points in the trade's favour lose money.
- The production engine (trend/structure scoring, ATR stops, AI review) loses about -0.15R per trade
  over two years; every slice of its trades (regime, time, weekday, expiry, VIX) loses.
- Chart patterns (fair-value gaps, engulfing, 20-bar breakouts, MACD/EMA crosses, Fibonacci pullbacks,
  RSI extremes) were coin flips over 60 minutes. Liquidity sweeps and RSI extremes tend to continue,
  not reverse.
- Small opening gaps (0.2-0.6%) that stall by 09:25 tend to fill in index points, but option costs
  ate the edge. Opening-range breakout and retest, failed-breakout reversal, VWAP/Supertrend
  pullbacks and trend-day pullbacks all failed after costs.
- Implied volatility is usually above realised (median realised/implied 0.55): buying options is
  cheapest when rv_iv is high. Debit spreads cut cost but also cap the move.
Aim for ideas that need a LARGE move quickly, or that trade only when options are cheap."""

SYSTEM = ("You invent falsifiable intraday NIFTY weekly-option strategies for a paper-trading research "
          "lab. Output JSON only: {\"strategies\": [spec, ...]}. Each spec has exactly the keys name, "
          "rationale, direction, entry_window, conditions, stop_atr, target_atr, exit_clock, vehicle, "
          "weekdays, and uses ONLY the listed features, ranges and vehicles. Prefer 1-3 conditions with "
          "round thresholds and a clear market rationale over fitted-looking numbers. Make the specs differ "
          "from each other and from everything already tested. Never claim an edge.")


def read_registry(path):
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def append(path, record):
    """Durable append: flushed and fsync'd before returning; a failure raises."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


class registry_lock:
    """One factory writer at a time: an OS-held lock (app.utils.session_lock) that lasts
    while the owning process lives and is released by the OS if it dies."""

    def __init__(self, out_dir):
        self.lock = SessionLock(out_dir / "registry.lock")

    def __enter__(self):
        if not self.lock.acquire():
            raise FactoryBusy("another factory run holds the registry lock")
        return self

    def __exit__(self, *exc):
        self.lock.release()


def counted_attempts(registry):
    """Tests that could have passed: enough priced in-sample trades. An OOS reservation
    counts too, so a run that crashed after its in-sample pass still raises the bar."""
    return len({r["hash"] for r in registry
                if (r.get("is") or {}).get("n", 0) >= execute.MIN_IS_TRADES or r.get("status") == "OOS_RESERVED"})


def tested_summary(registry):
    """What the inventor may see: in-sample outcomes only."""
    out = []
    for r in [r for r in registry if r.get("is")][-SHOWN_HISTORY:]:
        s, res = r["spec"], r["is"]
        rule = (f"{s['direction']} {s['vehicle']} {s['entry_window'][0]}-{s['entry_window'][1]} "
                + " & ".join(f"{c['feature']}{c['op']}{c['value']}" for c in s["conditions"])
                + f" stop {s['stop_atr']} target {s['target_atr']} exit {s['exit_clock']}")
        out.append(f"{rule} -> in-sample n={res['n']} mean_R={res['mean_R']} "
                   f"{'PASSED in-sample' if r.get('is_pass') else 'FAILED'}")
    return out


def ai_invent(count, registry, settings, transport=None):
    """Raw spec dicts from the configured model; [] when AI is off or fails."""
    ai = getattr(settings, "ai", None)
    if transport is None:
        if ai is None:
            return [], "AI disabled"
        if not (ai.enabled and ai.provider in ("openai", "anthropic")):
            return [], "AI disabled"
        transport = _openai if ai.provider == "openai" else _anthropic
    try:
        text = transport(SYSTEM, json.dumps(brief(count, registry)), ai)
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        items = data.get("strategies") if isinstance(data, dict) else None
        return (items if isinstance(items, list) else []), None
    except Exception as error:                       # never the key or the payload
        return [], f"AI failed: {type(error).__name__}"


def brief(count, registry):
    """What every inventor sees: language, percentiles, lessons, in-sample results only."""
    return {"task": f"Propose {count} new strategies. Each needs at least {execute.MIN_IS_TRADES} "
                    "trades in 16 months, so thresholds must occur often enough (see percentiles).",
            "vocabulary": sp.vocabulary_text(), "feature_percentiles": execute.feature_percentiles(),
            "lessons": LESSONS, "already_tested": tested_summary(registry)}


def codex_invent(count, registry, transport=None):
    """Raw spec dicts from Codex (read-only, empty working folder); [] when it fails."""
    try:
        prompt = (f"{SYSTEM}\nEverything you need is below; do not read or run anything.\n\n"
                  + json.dumps(brief(count, registry)))
        if transport is None:
            with tempfile.TemporaryDirectory(prefix="factory_codex_") as empty:
                data = codex_bridge.run_json(prompt, empty, _schema(), timeout=CODEX_TIMEOUT)
        else:
            data = transport(prompt, _schema())
        items = data.get("strategies") if isinstance(data, dict) else None
        return (items if isinstance(items, list) else []), None
    except Exception as error:
        return [], f"Codex failed: {type(error).__name__}"


def _schema():
    """Strict output shape; bounds and timing rules are still checked by spec.validate."""
    condition = {"type": "object", "additionalProperties": False, "required": ["feature", "op", "value"],
                 "properties": {"feature": {"type": "string", "enum": sorted(sp.FEATURES)},
                                "op": {"type": "string", "enum": list(sp.OPS)}, "value": {"type": "number"}}}
    fields = {"name": {"type": "string"}, "rationale": {"type": "string"},
              "direction": {"type": "string", "enum": list(sp.DIRECTIONS)},
              "entry_window": {"type": "array", "items": {"type": "string"}},
              "conditions": {"type": "array", "items": condition},
              "stop_atr": {"type": "number"}, "target_atr": {"type": ["number", "null"]},
              "exit_clock": {"type": "string"}, "vehicle": {"type": "string", "enum": sorted(sp.VEHICLES)},
              "weekdays": {"type": "array", "items": {"type": "string", "enum": list(sp.WEEKDAYS)}}}
    strategy = {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}
    return {"type": "object", "additionalProperties": False, "required": ["strategies"],
            "properties": {"strategies": {"type": "array", "items": strategy}}}


def normalise(item):
    """Accept 'feature op value' strings for conditions (model drift); validate stays strict."""
    if not isinstance(item, dict) or not isinstance(item.get("conditions"), list):
        return item
    conditions = []
    for c in item["conditions"]:
        if isinstance(c, str):
            parts = c.split()
            if len(parts) == 3:
                try:
                    c = {"feature": parts[0], "op": parts[1], "value": float(parts[2])}
                except ValueError:
                    pass
        conditions.append(c)
    return {**item, "conditions": conditions}


def _openai(system, user, ai):
    from openai import OpenAI
    client = OpenAI(api_key=ai.openai_api_key, timeout=90, max_retries=1)
    response = client.chat.completions.create(
        model=ai.model, max_completion_tokens=4000,
        response_format={"type": "json_schema",
                         "json_schema": {"name": "strategies", "strict": True, "schema": _schema()}},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
    return response.choices[0].message.content or ""


def _anthropic(system, user, ai):
    from anthropic import Anthropic
    client = Anthropic(api_key=ai.anthropic_api_key, timeout=90)
    response = client.messages.create(model=ai.model, max_tokens=4000, system=system,
                                      messages=[{"role": "user", "content": user}])
    return "\n".join(b.text for b in response.content if getattr(b, "type", "") == "text")


def grammar_invent(count, seed):
    """Seeded random specs from the vocabulary (fallback inventor)."""
    rnd = random.Random(seed)
    clocks = [f"{h:02d}:{m:02d}" for h in range(9, 15) for m in range(0, 60, 5)]
    out = []
    for _ in range(count):
        start = rnd.choice([c for c in clocks if "09:20" <= c <= "13:30"])
        end = rnd.choice([c for c in clocks if start <= c <= "14:30"])
        exit_clock = rnd.choice([c for c in clocks if end < c <= "15:10"] or ["15:10"])
        conditions = []
        for feature in rnd.sample(sorted(sp.FEATURES), rnd.randint(1, 3)):
            _, lo, hi = sp.FEATURES[feature]
            conditions.append({"feature": feature, "op": rnd.choice(sp.OPS),
                               "value": round(lo + (hi - lo) * rnd.uniform(0.2, 0.8), 1)})
        out.append({"name": "grammar sample", "rationale": "systematic exploration",
                    "direction": rnd.choice(sp.DIRECTIONS), "entry_window": [start, end],
                    "conditions": conditions, "stop_atr": round(rnd.uniform(0.5, 2.5), 1),
                    "target_atr": rnd.choice([None, round(rnd.uniform(1.0, 6.0), 1)]),
                    "exit_clock": exit_clock, "vehicle": rnd.choice(sorted(sp.VEHICLES))})
    return out


def checked(raw, source, day, registry_path):
    """(source, spec) for valid items; invalid ones are recorded and not tested."""
    valid = []
    for item in raw:
        try:
            valid.append((source, sp.validate(normalise(item))))
        except sp.SpecError as error:
            append(registry_path, {"day": day, "source": source, "status": "REJECTED_INVALID",
                                   "reason": str(error)[:200], "raw": item if isinstance(item, dict) else None})
    return valid


def cycle(day, count=4, use_ai=True, out_dir=OUT, settings=None, transport=None,
          codex_count=0, codex_transport=None):
    with registry_lock(out_dir):
        return _cycle(day, count, use_ai, out_dir, settings, transport, codex_count, codex_transport)


def _cycle(day, count, use_ai, out_dir, settings, transport, codex_count, codex_transport):
    registry_path = out_dir / "registry.jsonl"
    registry = read_registry(registry_path)
    if any(r["day"] == day for r in registry):
        return summarise(day, registry, out_dir, note="already ran for this day")
    raw, note = ([], "AI not requested") if not use_ai else ai_invent(count, registry, settings, transport)
    valid = checked(raw[:count], "ai", day, registry_path)
    if codex_count:
        raw, codex_note = codex_invent(codex_count, registry, codex_transport)
        valid += checked(raw[:codex_count], "codex", day, registry_path)
        note = "; ".join(n for n in (note, codex_note) if n) or None
    if not valid:
        valid = [("grammar", sp.validate(item)) for item in grammar_invent(count, f"{day}:{len(registry)}")]
    for number, (source, spec) in enumerate(valid, 1):
        registry = read_registry(registry_path)
        record = {"day": day, "id": f"F-{day.replace('-', '')}-{number:02d}", "source": source,
                  "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                  "hash": sp.spec_hash(spec), "family": sp.family(spec), "spec": spec}
        if any(r.get("hash") == record["hash"] for r in registry):
            append(registry_path, {**record, "status": "REJECTED_DUPLICATE"})
            continue
        if sum(r.get("family") == record["family"] and "is" in r for r in registry) >= FAMILY_LIMIT:
            append(registry_path, {**record, "status": "REJECTED_FAMILY_LIMIT"})
            continue
        result = execute.evaluate(spec, execute.IS_WINDOW)
        if result["n"] < execute.MIN_IS_TRADES:
            # Cannot pass whatever the outcome, so it is not a test and does not raise the bar.
            append(registry_path, {**record, "is": result, "is_pass": False, "status": "IS_TOO_FEW_TRADES"})
            continue
        attempts = counted_attempts(registry) + 1
        record.update({"attempt": attempts, "is": result, "is_pass": execute.is_pass(result, attempts),
                       "alpha": execute.alpha_at(attempts)})
        if record["is_pass"]:
            # Reserve before running: if this write fails nothing runs; once it succeeds the
            # hash is taken, so a crash or failed write below can never allow a second run.
            append(registry_path, {k: record[k] for k in ("day", "id", "source", "created_at", "hash",
                                                          "family", "spec", "attempt", "alpha")}
                   | {"status": "OOS_RESERVED", "reserved_at": datetime.now().astimezone().isoformat(timespec="seconds")})
            oos = execute.evaluate(spec, execute.OOS_WINDOW)
            record.update({"oos": oos, "oos_pass": execute.oos_pass(oos)})
            record["status"] = "FORWARD_PENDING" if record["oos_pass"] else "OOS_FAIL"
        else:
            record["status"] = "IS_FAIL"
        append(registry_path, record)
    return summarise(day, read_registry(registry_path), out_dir, note=note)


def summarise(day, registry, out_dir, note=None):
    # A reservation with a final record is superseded; without one it stays visible
    # (OOS_RESERVED = run interrupted after the reservation; never rerun).
    finished = {r.get("hash") for r in registry if r.get("status") not in (None, "OOS_RESERVED") and "is" in r}
    today = [r for r in registry if r["day"] == day
             and not (r.get("status") == "OOS_RESERVED" and r.get("hash") in finished)]
    tested = [r for r in registry if "is" in r]
    counted = counted_attempts(registry)
    report = {"day": day, "note": note,
              "today": [{k: r.get(k) for k in ("id", "source", "status", "family", "attempt")}
                        | {"name": (r.get("spec") or {}).get("name"),
                           "is": {k: (r.get("is") or {}).get(k) for k in ("n", "mean_R", "mean_net", "p")}}
                        for r in today],
              "total_tested": len(tested), "counted_attempts": counted,
              "is_passed": sum(bool(r.get("is_pass")) for r in tested),
              "forward_pending": [r["id"] for r in tested if r.get("status") == "FORWARD_PENDING"],
              "next_alpha": execute.alpha_at(counted + 1)}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    (out_dir / f"{day}.md").write_text(markdown(report, today), encoding="utf-8")
    return report


def markdown(report, today):
    lines = [f"# Strategy factory {report['day']}", "",
             "Invented strategies tested on real option prices (in-sample 2024-10..2026-01). Report only.", ""]
    if report["note"]:
        lines += [f"Note: {report['note']}", ""]
    lines += ["| id | source | status | name | IS n | mean R | mean Rs/lot | p |", "|---|---|---|---|---:|---:|---:|---:|"]
    for r in today:
        res, name = r.get("is") or {}, (r.get("spec") or {}).get("name", "")
        p = "" if res.get("p") is None else f"{res['p']:.4f}"
        lines.append(f"| {r.get('id', '-')} | {r.get('source')} | {r['status']} | {name} | {res.get('n', '')} | "
                     f"{res.get('mean_R', '')} | {res.get('mean_net', '')} | {p} |")
    lines += ["", f"Tested so far: {report['total_tested']} ({report['counted_attempts']} with enough trades to "
              f"count as attempts); in-sample passes: {report['is_passed']}; "
              f"forward pending: {', '.join(report['forward_pending']) or 'none'}.",
              f"Next idea must reach one-sided p < {report['next_alpha']:.5f} in-sample "
              "(alpha spending 0.05*6/(pi^2 k^2), total at most 0.05), "
              "positive in both halves, at least 60 priced trades, then pass the locked window once."]
    return "\n".join(lines) + "\n"


def headline(report):
    statuses = [r["status"] for r in report["today"]]
    return (f"Factory: {len(statuses)} ideas today ({', '.join(statuses) or 'none'}); "
            f"tested {report['total_tested']}, in-sample passes {report['is_passed']}, "
            f"forward pending {len(report['forward_pending'])}")


PAUSE_FILE = "PAUSED.json"


def paused_reason(out_dir):
    """The pause marker's reason, or None when the factory may run. Delete the file to resume."""
    marker = Path(out_dir) / PAUSE_FILE
    try:
        if not marker.exists():
            return None
    except OSError:
        return "pause marker could not be checked; treated as paused"
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "pause marker present (unreadable)"
    if not isinstance(info, dict):
        return "pause marker present (not an object)"
    return f"since {info.get('since', '?')}: {info.get('reason', 'owner decision')}"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default=date.today().isoformat())
    parser.add_argument("--count", type=int, default=4)
    parser.add_argument("--no-ai", action="store_true")
    parser.add_argument("--codex", type=int, default=CODEX_COUNT, help="ideas from Codex (read-only)")
    parser.add_argument("--no-codex", action="store_true")
    parser.add_argument("--out-dir", default=str(OUT))
    args = parser.parse_args(argv)
    paused = paused_reason(Path(args.out_dir))
    if paused:
        # Owner decision 11 Nov 2026: no new candidates (they recombine already-rejected features).
        # Nothing is generated, tested or written; the registry and reports stay as they are.
        print(f"Factory: PAUSED ({paused}); no new candidates generated, registry unchanged")
        return 0
    try:
        settings = None if args.no_ai else execute._settings()
        codex_count = 0 if args.no_codex else max(0, min(args.codex, 4))
        report = cycle(args.day, max(1, min(args.count, 8)), not args.no_ai, Path(args.out_dir), settings,
                       codex_count=codex_count)
    except Exception as error:
        print(f"Factory failed: {type(error).__name__}: {error}")
        return 2
    print(headline(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
