"""Intraday early-alert watcher: emails observed market events. REPORT ONLY.

    python scripts/early_alerts.py            keep running: weekdays 09:10 .. FII/DII evening email
    python scripts/early_alerts.py --once     run every check once, print, send nothing

Reads files written by the engine (data/<day>/), the intel collector and the F3
recorder. Its only broker call is the READ-ONLY balance lookup used to size order
plans (every 30 min in market hours). It never changes engine settings, rules or risk
limits and never sends an order: order TICKETS are emails for the owner to act on, or not.
Stop it any time by creating data/EARLY_ALERTS_STOP.

Throttle: each alert key once per day, per-kind cooldowns, at most DAILY_CAP intraday
emails (tickets, entry-flow and the evening FII/DII summary are exempt).
State: data/early_alerts/<day>.json.
"""

import argparse
import json
import sys
import time
from datetime import datetime, time as dtime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.alerts.email import EmailNotifier  # noqa: E402
from app.config.settings import PROJECT_ROOT, load_settings  # noqa: E402
from app.reports import early_alerts as ea  # noqa: E402
from app.utils.time_utils import IST, now_ist  # noqa: E402

DAILY_CAP = 8
POLL_SECONDS = 20                     # order tickets should arrive quickly
START, MARKET_END, EVENING_END = dtime(9, 10), dtime(15, 35), dtime(23, 0)


def intel_dir():
    return Path(json.loads((ROOT / "intel" / "intel_config_news.json").read_text(encoding="utf-8"))["data_dir"])


def load_state(path, now):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("day") == now.date().isoformat():
            return state
    except (OSError, ValueError):
        pass
    return {"day": now.date().isoformat(), "started_at": now.isoformat(), "sent": {}, "last_by_kind": {},
            "count": 0, "global_baseline": {}}


def state_file(data_dir, now):
    # Own folder: never creates data/<date> (replay treats date folders as sessions).
    # rc-.44 (Codex round 4): no I/O here; save_state creates the folder inside its own guard, so a
    # storage error at day rollover cannot stop the watcher.
    return data_dir / "early_alerts" / f"{now.date().isoformat()}.json"


def save_state(path, state):
    """Codex 18 Nov (rc-.44): a Windows sharing violation on the state file must never stop the
    watcher (it killed the collector twice, Oct). Retry the replace; if it still fails, log it and
    keep polling: the in-memory state is saved on a later poll."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        for attempt in range(20):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
        tmp.replace(path)
    except OSError as error:
        print(f"{now_ist():%H:%M:%S} state not saved ({type(error).__name__}); retrying next poll", flush=True)


# ------------------------------------------------------------ operations jobs
# The watcher also coordinates the daily research chain, which was manual (the 14-Oct
# forward-test prediction was missed), and supervises the intel collector (it died
# silently twice). Jobs run as separate processes; each runs once per day and its
# exit code is kept in the day's state.
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
PYW = str(ROOT / ".venv" / "Scripts" / "pythonw.exe")
PREDICT_AT = dtime(9, 47)
POST_SESSION_AFTER = dtime(15, 45)
POST_SESSION_GIVE_UP = dtime(18, 0)
COLLECTOR_STALE_SECONDS = 300
COLLECTOR_CHECK_SECONDS = 60
CREATE_NO_WINDOW = 0x08000000


# ------------------------------------------------------------ sleep handling
# 16 Oct: the lid/power button put the laptop to sleep 14:44-17:44 and the session
# silently missed its last 45 minutes. Software cannot override lid/button sleep (an
# owner power setting), but it can block IDLE sleep in the trading window, say when
# the machine was asleep, and retry emails that failed right after a resume.
AWAKE_FROM, AWAKE_UNTIL = dtime(7, 0), dtime(16, 30)      # weekdays: brief inputs .. post-session
SLEEP_GAP_SECONDS = 120                                    # loop polls every 20 s
SLEEP_ALERT_DELAY_SECONDS = 90                             # let the network come back first
SESSION_WINDOW = (dtime(9, 5), dtime(15, 35))
RETRY_SECONDS, RETRY_MAX = 120, 4


def awake_wanted(now):
    return now.weekday() < 5 and AWAKE_FROM <= now.time() < AWAKE_UNTIL


def set_awake(on):
    """Block (or release) automatic idle sleep for this thread's lifetime. Windows only."""
    import os
    if os.name != "nt":
        return False
    import ctypes
    flags = 0x80000000 | (0x00000001 if on else 0)     # ES_CONTINUOUS [| ES_SYSTEM_REQUIRED]
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))


def note_gap(state, before, now):
    """Record a wall-clock gap between polls (the machine was suspended)."""
    if before is not None and (now - before).total_seconds() > SLEEP_GAP_SECONDS:
        state.setdefault("sleeps", []).append({"from": before.isoformat(), "to": now.isoformat()})


def sleep_alerts(state, now):
    """One OPS email per sleep that overlapped a weekday session window."""
    out = []
    for gap in state.get("sleeps", []):
        start, end = datetime.fromisoformat(gap["from"]), datetime.fromisoformat(gap["to"])
        if gap.get("alerted") or (now - end).total_seconds() < SLEEP_ALERT_DELAY_SECONDS:
            continue
        gap["alerted"] = True
        lo = max(start, start.replace(hour=SESSION_WINDOW[0].hour, minute=SESSION_WINDOW[0].minute,
                                      second=0, microsecond=0))
        hi = min(end, start.replace(hour=SESSION_WINDOW[1].hour, minute=SESSION_WINDOW[1].minute,
                                    second=0, microsecond=0))
        if start.weekday() >= 5 or hi <= lo:
            continue                                              # overnight / weekend: state only
        minutes = (end - start).total_seconds() / 60
        missed = int((hi - lo).total_seconds() // 300)
        out.append(ea.alert(f"sleep:{gap['from']}", "OPS",
                            f"Laptop was ASLEEP {start:%H:%M}-{end:%H:%M}: session paused",
                            f"The computer was suspended from {start:%H:%M:%S} to {end:%H:%M:%S} "
                            f"({minutes:.0f} min). The engine, market feed and alerts were paused; about {missed} "
                            "scheduled 5-minute cycles in market hours were missed, and any open paper "
                            "position was not monitored.\n"
                            "Likely cause: lid closed or power button (idle sleep is blocked 07:00-16:30 on "
                            "weekdays). Keep the lid open, or set 'When I close the lid' to 'Do nothing' "
                            "when plugged in.", now))
    return out


def queue_retry(state, a, now):
    state.setdefault("retry", []).append({"alert": a, "attempts": 1,
                                          "next_at": (now.timestamp() + RETRY_SECONDS)})


def gate_retry_superseded(state, r):
    """rc-.44 (Codex round 4): a queued gate OFF email is obsolete once the recovery (PASS) email has
    gone out; resending it afterwards would say real trading is OFF when it is not."""
    a = r.get("alert") or {}
    key = str(a.get("key") or "")
    # Codex round 5: only once the recovery email was DELIVERED (admission alone is not delivery).
    # Codex round 8: and only a recovery delivered AFTER this OFF alert was raised (a later outage's
    # alert is never dropped because of an earlier recovery).
    delivered = state.get("delivered", {}).get("ops:preopen_gate:pass")
    return (key.startswith("ops:preopen_gate:") and key != "ops:preopen_gate:pass"
            and bool(delivered) and str(delivered) > str(a.get("at") or ""))


def gate_retry_stale(state, r, verdict):
    """True when a queued gate email no longer describes the gate: an OFF email after the recovery
    was delivered, or a recovery (PASS) email when today's PASS is no longer valid. `verdict` is
    called only for a queued PASS email; any error counts as not valid."""
    key = str((r.get("alert") or {}).get("key") or "")
    if not key.startswith("ops:preopen_gate:"):
        return False
    try:
        valid = verdict() is None
    except Exception:
        valid = None                                           # cannot tell
    if key != "ops:preopen_gate:pass":
        # Codex round 7: an OFF email is stale once recovery was delivered OR today's PASS is valid now.
        return gate_retry_superseded(state, r) or valid is True
    return valid is not True


def mark_delivered(state, a, now):
    state.setdefault("delivered", {})[a["key"]] = now.isoformat()


def due_retries(state, now):
    state["retry"] = [r for r in state.get("retry", []) if not gate_retry_superseded(state, r)]
    due = [r for r in state.get("retry", []) if r["next_at"] <= now.timestamp()]
    state["retry"] = [r for r in state.get("retry", []) if r not in due]
    return due


def run_job(args, timeout=900):
    import subprocess
    try:
        done = subprocess.run([PY, *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                              creationflags=CREATE_NO_WINDOW)
        return done.returncode, (done.stdout or "")[-1500:]
    except Exception as error:
        return -1, type(error).__name__


def stage_months(today):
    """Months to stage official bars for: this month, and the previous one in its first week
    (same rule as research.stage_official_month.months_to_stage)."""
    from datetime import timedelta
    return sorted({today.strftime("%Y-%m"), (today - timedelta(days=7)).strftime("%Y-%m")})


SESSION_END_FROM = "15:25"


def session_ended(settings, day):
    """A shutdown logged at/after the close. On 16 Oct the 10:12 mid-day restart's
    "session ended" row made the jobs run while the engine was still live (rc 3)."""
    path = settings.storage.data_path() / day.isoformat() / "system_events.csv"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any("session ended" in line and line[11:16] >= SESSION_END_FROM for line in lines)


EVIDENCE_JOBS = ROOT / "research" / "reports" / "daily" / "jobs"


def session_finality(settings, day):
    """(clean, lines): the engine's own close verdict (safety marker) and the strict
    evidence job, reported beside the research jobs' exit codes (30 Oct, review R7):
    jobs succeeding is not a clean shutdown. Read only: the marker is never changed."""
    lines, clean = [], True
    try:
        marker = json.loads((settings.storage.data_path() / "safety_session.json").read_text(encoding="utf-8"))
        # LiveSafety writes CLEAN as {state, closed_at}, UNRESOLVED with started_at and
        # closed_at, and ARMED (still running / killed) with started_at only.
        stamp = datetime.fromisoformat(str(marker.get("closed_at") or marker.get("started_at")))
        if stamp.tzinfo is None or stamp.astimezone(IST).date().isoformat() != day:
            raise ValueError("marker is for another session")
        reasons = ", ".join(marker.get("reasons") or [])
        exposure = ("flat" if marker.get("state") == "CLEAN" else
                    "flat or resolved" if marker.get("exposure_unresolved", True) is False else "UNRESOLVED")
        lines.append(f"Session close marker: {marker.get('state')}{' (' + reasons + ')' if reasons else ''}; "
                     f"exposure {exposure}")
        recovered = ", ".join(f"{r.get('lane')} {r.get('fault')} x{r.get('fault_events')}"
                              for r in marker.get("recovered_faults") or [])
        if recovered:
            lines.append(f"Recovered during the session (entries were halted meanwhile): {recovered}")
        clean = marker.get("state") == "CLEAN"
    except (OSError, ValueError, AttributeError):
        lines.append("Session close marker: missing or not for this session")
        clean = False
    try:
        job = json.loads((EVIDENCE_JOBS / f"{day}.json").read_text(encoding="utf-8"))
        detail = job.get("error_detail") or job.get("error")
        lines.append(f"Strict evidence: {job.get('state')}{' (' + detail + ')' if detail else ''}")
        clean = clean and job.get("state") == "COMPLETE"
    except (OSError, ValueError, AttributeError):
        lines.append("Strict evidence: no record")
        clean = False
    return clean, lines


def daily_jobs(settings, state, now):
    """Returns alert dicts for the owner (summary / failures)."""
    jobs = state.setdefault("jobs", {})
    day = now.date().isoformat()
    out = []
    if now.time() >= PREDICT_AT and "dw_predict" not in jobs and now.time() < MARKET_END:
        # 24 Oct (local runtime): the frozen DW reader uses <project>/data/<day>;
        # copy the complete rows of its two inputs first (no-op when not mirrored).
        mirror_rc, _ = run_job(["scripts/runtime_mirror.py", "--prefix-day", day], timeout=120)
        rc, text = run_job(["-m", "research.forward_dw", "--predict", "--day", day])
        jobs["dw_predict"] = {"at": now.isoformat(), "rc": rc, "tail": text[-300:], "mirror_rc": mirror_rc}
    if now.time() >= POST_SESSION_AFTER and "post_session" not in jobs:
        if not session_ended(settings, now.date()):
            if now.time() >= POST_SESSION_GIVE_UP:
                jobs["post_session"] = {"at": now.isoformat(), "rc": "NO_SESSION_END"}
            return out
        results = {}
        # Official bars arrive the session after; the previous month is re-staged in the
        # first week of a month so its last session is not lost (21 Oct 2026).
        stage = ["-m", "research.stage_official_month"]
        for month in stage_months(now.date()):
            stage += ["--month", month]
        # 24 Oct (local runtime): mirror the runtime into <project>/data first, so
        # readers that hard-code it (DW forward, daywalk) see today; again at the
        # end for files the jobs wrote. Both are no-ops when DATA_DIR is data.
        for name, args in (("mirror", ["scripts/runtime_mirror.py"]),
                           ("postmortem", ["scripts/postmortem.py", "--day", day]),
                           ("dw_score", ["-m", "research.forward_dw", "--score", "--day", day]),
                           ("orderflow_bars", ["-m", "research.orderflow_bars", day]),
                           ("daywalk", ["-m", "research.daywalk", day]),
                           # 6 Nov: Market Evidence v1 forward labels (separate write-once file) and
                           # daily shadow report; needs orderflow_bars first. Report only.
                           ("market_evidence", ["-m", "research.market_evidence_outcomes", "--day", day]),
                           # VX1-F needs the official bars: 2 read-only candle calls per month are
                           # STAGED (history/staging; history files are never written, CM10),
                           # then matured forecasts are bound to a write-once outcome snapshot.
                           ("history_index", stage),
                           ("vx1_score", ["-m", "research.decision.vx1_forward", "--score"]),
                           # 28 Oct: rules learned from earlier trades, judged on later ones
                           # (walk-forward + forward). Report only.
                           ("learning", ["-m", "research.learning_loop", "--day", day]),
                           # AI-invented strategies tested on real option prices; one OOS run each.
                           ("factory", ["-m", "research.factory.run", "--day", day]),
                           # 30 Oct: shadow thesis desk scorecard (FULL vs PRICE_ONLY vs engine). Report only.
                           ("thesis_score", ["-m", "research.thesis_desk.score", "--day", day]),
                           ("mirror_after", ["scripts/runtime_mirror.py"])):
            if name == "vx1_score" and results["history_index"]["rc"] != 0:
                results[name] = {"rc": "SKIPPED", "tail": "history_index failed; nothing bound"}
                continue
            rc, text = run_job(args)
            results[name] = {"rc": rc, "tail": text[-400:]}
        clean, finality = session_finality(settings, day)
        jobs["post_session"] = {"at": now.isoformat(), "results": results,
                                "finality": {"clean": clean, "lines": finality}}
        pm = results["postmortem"]["tail"].strip().splitlines()
        learned = [line for name in ("learning", "factory", "thesis_score", "market_evidence")
                   for line in results[name]["tail"].splitlines()
                   if line.startswith(("Learning: ", "Factory: ", "Thesis desk: ", "Market evidence: "))]
        summary = [f"{name}: {'OK' if r['rc'] == 0 else 'FAILED (' + str(r['rc']) + ')'}" for name, r in results.items()]
        out.append(ea.alert("ops:post_session", "OPS", f"Post-session jobs {day}: "
                            + ("all OK" if all(r["rc"] == 0 for r in results.values()) else "some FAILED")
                            + ("; session close CLEAN" if clean else "; session close NOT CLEAN"),
                            "\n".join(finality + [""] + summary + ["", *pm[-2:], *learned]), now))
    return out


VX1_LIVE = (dtime(10, 20), dtime(14, 14))            # first bar closes 10:20; last 14:10 + 3 min


def vx1_forward_step(settings, state, now):
    """VX1-F (owner-approved 2026-10-20): observational forecast log, written in real
    time. Never an alert, never read by the engine. A failure is counted, not raised."""
    if not VX1_LIVE[0] <= now.time() <= VX1_LIVE[1]:
        return
    try:
        from research.decision import vx1_forward
        written = vx1_forward.step(settings, now)
        if written:
            state["vx1_records"] = state.get("vx1_records", 0) + written
    except Exception as error:                          # a research log must not stop the watcher
        state["vx1_errors"] = state.get("vx1_errors", 0) + 1
        state["vx1_last_error"] = f"{now:%H:%M:%S} {type(error).__name__}"


def supervise_collector(state, now):
    """Restart the intel collector when its heartbeat is stale (its lock prevents a duplicate)."""
    last = state.get("collector_checked_at")
    if last and (now - datetime.fromisoformat(last)).total_seconds() < COLLECTOR_CHECK_SECONDS:
        return []
    state["collector_checked_at"] = now.isoformat()
    if (intel_dir() / "STOP").exists():
        return []                                         # stopped on purpose by the owner
    status_path = intel_dir() / "collector_status.json"
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
        age = (now - datetime.fromisoformat(status["updated_at"])).total_seconds()
        stale = status.get("state") != "RUNNING" or age > COLLECTOR_STALE_SECONDS
    except (OSError, ValueError, KeyError):
        stale, age = True, None
    if not stale:
        state["collector_stale_seen"] = 0
        return []
    # One unreadable/stale read can be a race with the collector's own write: act only
    # on the second consecutive stale check (about a minute apart).
    state["collector_stale_seen"] = state.get("collector_stale_seen", 0) + 1
    if state["collector_stale_seen"] < 2:
        return []
    restarts = state.setdefault("collector_restarts", [])
    if restarts and (now - datetime.fromisoformat(restarts[-1])).total_seconds() < 900:
        return []                                         # at most one restart per 15 min
    import subprocess
    try:
        subprocess.Popen([PYW, "scripts/intel_session.py", "--config", "intel/intel_config_news.json"],
                         cwd=ROOT, creationflags=CREATE_NO_WINDOW)
        outcome = "restart launched"
    except Exception as error:
        outcome = f"restart FAILED ({type(error).__name__})"
    restarts.append(now.isoformat())
    return [ea.alert(f"ops:collector:{now:%H%M}", "OPS", f"Intel collector was down: {outcome}",
                     f"collector_status.json was {'missing/unreadable' if age is None else f'{age:.0f}s old'}"
                     f" (state {status.get('state') if age is not None else 'unknown'}). {outcome}.\n"
                     "Check C:\\NiftyData\\intel\\collector_errors.log for the cause.", now)]


FUNDS_REFRESH_SECONDS = 1800
FUNDS_QUIET = (dtime(9, 25), dtime(9, 35))         # never during S3's decision window


def refresh_funds(state, now):
    """READ-ONLY balance (GET /user/get-funds-and-margin) every 30 min while the market
    is open, for sizing order plans. Settings are reloaded each time so the token the
    owner renews in the morning is used. The balance is never logged."""
    if not dtime(9, 0) <= now.time() < MARKET_END or FUNDS_QUIET[0] <= now.time() <= FUNDS_QUIET[1]:
        return
    last = state.get("funds_at")
    if last and (now - datetime.fromisoformat(last)).total_seconds() < FUNDS_REFRESH_SECONDS:
        return
    import logging
    from app.broker.upstox import BrokerError, UpstoxClient
    logging.getLogger("nifty").disabled = True
    client = None
    try:
        client = UpstoxClient(load_settings())
        value = client.funds().get("available_margin")
        state["funds"] = float(value) if isinstance(value, (int, float)) else None
    except (BrokerError, Exception):
        state["funds"] = None                            # sizing then fails closed
    finally:
        state["funds_at"] = now.isoformat()
        if client is not None:
            client.session.close()
        logging.getLogger("nifty").disabled = False


def gate_verdict(settings, data_dir, now):
    """rc-.44: the engine's own check of today's artifact (None = a PASS the engine accepts)."""
    from app.live import preopen
    return preopen.verify(preopen.artifact_path(data_dir, now.date().isoformat()),
                          preopen.load_key(preopen.default_key_path()), now, root=PROJECT_ROOT,
                          reprice_enabled=settings.live.entry_reprice_enabled,
                          capital_allocation=settings.live.capital_allocation)


def candidates(settings, state, now, started):
    data_dir = settings.storage.data_path()
    day_dir = data_dir / now.date().isoformat()
    brief_path = day_dir / "morning_brief.json"
    brief = json.loads(brief_path.read_text(encoding="utf-8")) if brief_path.exists() else None
    out = []
    if now.time() < MARKET_END:
        out += ea.gap_check(day_dir, brief, now)
        out += ea.global_check(intel_dir(), state["global_baseline"], now)
        out += ea.news_check(intel_dir(), started, now, state["sent"])
        out += ea.vix_check(day_dir, now)
        # Only once today's engine has started (holidays: no folder; a failed start
        # already emails from scheduled_session.py).
        if day_dir.exists():
            try:
                status = json.loads((data_dir / "runtime_status.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                status = None
            out += ea.engine_health_check(status, now, state.setdefault("engine_streak", {}))
            # rc-.9: the outbox's durable fault record, read directly (not via the engine).
            out += ea.outbox_fault_check(data_dir, now)
            out += ea.risk_fault_check(data_dir, now)          # rc-.10: risk-worker fault record
        spot = [r for r in ea._rows(day_dir / "candles_5m.csv")
                if r.get("instrument_key") == ea.NIFTY and r["timestamp"][:10] == now.date().isoformat()]
        out += ea.trend_check(spot, now)
        try:
            from research.orderflow_bars import bars
            today_bars = bars(now.date().isoformat())
            out += ea.flow_check(today_bars, spot, now)
            # Folded into the order ticket (one email per entry, not two).
            entry_flow = ea.entry_flow_check(day_dir, today_bars, now)
        except (OSError, ValueError, IndexError):
            entry_flow = []                               # no ticks yet / file being written
        notes = {a["key"][len("entry:"):][:16]: a["subject"] for a in entry_flow}
        funds_at = datetime.fromisoformat(state["funds_at"]) if state.get("funds_at") else None
        out += ea.ticket_check(day_dir, now, notes, funds=state.get("funds"), funds_at=funds_at, settings=settings)
    out += ea.institutional_check(intel_dir(), now.date(), now)
    return out


def main(argv=None):
    # 11 Nov 2026: printing an alert subject containing a rupee sign to the cp1252 stdout
    # of the headless watcher raised UnicodeEncodeError and killed it at 09:47.
    from app.utils.console import harden_console
    harden_console(line_buffering=True)
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    data_dir = settings.storage.data_path()
    stop = data_dir / "EARLY_ALERTS_STOP"
    now = now_ist()
    state_path = state_file(data_dir, now)
    state = load_state(state_path, now)
    if args.once:
        for a in candidates(settings, dict(state, sent=dict(state["sent"])), now,
                            datetime.fromisoformat(state["started_at"])):
            print(f"[{a['kind']}] {a['subject']}\n  {a['body']}\n")
        return 0
    notifier = EmailNotifier(settings.alerts)
    stop.unlink(missing_ok=True)
    last_poll, awake = None, False
    # Runs across days: after each evening it idles and resumes at 09:10 on the next
    # weekday with a fresh per-day state. Stop it with data/EARLY_ALERTS_STOP.
    while True:
        now = now_ist()
        if stop.exists():
            break
        if state["day"] != now.date().isoformat():
            save_state(state_path, state)
            state_path = state_file(data_dir, now)
            state = load_state(state_path, now)
        note_gap(state, last_poll, now)
        last_poll = now
        if awake_wanted(now) != awake:
            awake = awake_wanted(now)
            set_awake(awake)
        finished = now.time() >= EVENING_END or ("fii_dii" in state["sent"] and now.time() >= MARKET_END)
        found = []
        try:
            # rc-.44: pre-open gate FAIL / did-not-run / recovery (08:51-10:45), first so another
            # check's failure cannot hide it.
            found += ea.preopen_gate_check(data_dir, now, state["sent"], settings.risk.exchange_holidays,
                                           verify=lambda: gate_verdict(settings, data_dir, now),
                                           live=not settings.live.paper_mode)
        except Exception as error:
            print(f"{now:%H:%M:%S} gate check failed: {type(error).__name__}", flush=True)
        try:
            found += supervise_collector(state, now)                     # every day, all hours
            # 07:30-09:05 weekdays: token / collector down before the brief (passive read).
            found += ea.premarket_source_check(intel_dir(), now, state.setdefault("premarket_seen", {}),
                                               settings.risk.exchange_holidays)
            # 27 Oct: sustained low free RAM (paging stalled the engine all session).
            found += ea.memory_check(now, state.setdefault("memory_seen", {}), settings.risk.exchange_holidays)
            if now.weekday() < 5 and now.time() >= START:
                found += daily_jobs(settings, state, now)
                vx1_forward_step(settings, state, now)
                if not finished:
                    refresh_funds(state, now)
                    found += candidates(settings, state, now, datetime.fromisoformat(state["started_at"]))
        except Exception as error:                         # a bad read must not kill the watcher
            print(f"{now:%H:%M:%S} check failed: {type(error).__name__}", flush=True)
        found += sleep_alerts(state, now)
        ready = ea.admit(found, state, now, DAILY_CAP)
        for a in ready:
            result = notifier.send(f"[ALERT] {a['subject']}",
                                   a["body"] + "\n\nObserved-event alert. Report only; not a trade instruction.")
            print(f"{now:%H:%M:%S} {a['kind']} {result.status}: {a['subject']}", flush=True)
            a["email"] = result.status
            if result.status == "OK":
                mark_delivered(state, a, now)
            else:
                queue_retry(state, a, now)
        for r in due_retries(state, now):                  # e.g. network not back after a resume
            a = r["alert"]
            # Codex round 6: re-check each queued gate email right before sending it (a recovery
            # delivered earlier in this batch, or a PASS that is no longer valid).
            if gate_retry_stale(state, r, lambda: gate_verdict(settings, data_dir, now)):
                print(f"{now:%H:%M:%S} {a['kind']} RETRY dropped (gate state changed): {a['subject']}", flush=True)
                if a.get("key") == "ops:preopen_gate:pass":
                    # Codex round 9: an undelivered recovery that was dropped is re-armed, so a later
                    # genuine recovery is still emailed.
                    state.get("sent", {}).pop("ops:preopen_gate:pass", None)
                continue
            result = notifier.send(f"[ALERT] {a['subject']}", a["body"] + "\n\nObserved-event alert (resent after "
                                   "a failed delivery). Report only; not a trade instruction.")
            print(f"{now:%H:%M:%S} {a['kind']} RETRY {r['attempts']} {result.status}: {a['subject']}", flush=True)
            if result.status == "OK":
                a["email"] = f"OK (retry {r['attempts']})"
                mark_delivered(state, a, now)
            elif r["attempts"] + 1 < RETRY_MAX:
                state["retry"].append({"alert": a, "attempts": r["attempts"] + 1,
                                       "next_at": now.timestamp() + RETRY_SECONDS})
            found.append(a)                                # forces a state save below
        if ready:
            state.setdefault("log", []).extend(ready)
        if ready or found or now.second < POLL_SECONDS:
            save_state(state_path, state)
        time.sleep(POLL_SECONDS)
    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
