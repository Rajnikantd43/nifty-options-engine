"""Intraday early-alert checks (owner request 2026-10-14). REPORT ONLY.

Each check reads stored files written by other processes (engine journals, intel
collector records, F3 order-flow ticks) and returns alerts describing OBSERVED facts.
Nothing here forecasts, trades, or touches engine rules or risk limits. The
order-flow check is an untested observation and says so.

Every alert has a stable `key`; the watcher sends a key at most once per day and
enforces a per-kind cooldown and a daily cap.
"""

import csv
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

NIFTY = "NSE_INDEX|Nifty 50"
GLOBAL_WATCH = (("GLOBAL_INDEX|DOW FUTURES", "Dow futures"), ("GLOBAL_INDEX|^N225", "Nikkei 225"),
                ("GLOBAL_INDEX|^HSI", "Hang Seng"))
GLOBAL_MOVE_PCT = 0.5
GAP_SURPRISE_POINTS = 40
VIX_JUMP_PCT = (5.0, 10.0)
FLOW_MIN_RATIO = 0.15
FLOW_BARS = 3
NEWS_SCOPES = ("MARKET_WIDE", "INDEX_HEAVYWEIGHT")


def _rows(path):
    if not Path(path).exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _dt(v):
    try:
        out = datetime.fromisoformat(v)
        return out if out.tzinfo else None
    except (TypeError, ValueError):
        return None


def _intel(intel_dir, source, day):
    path = Path(intel_dir) / source / f"{day.isoformat()}.jsonl"
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def alert(key, kind, subject, body, at):
    return {"key": key, "kind": kind, "subject": subject, "body": body, "at": at.isoformat()}


# ------------------------------------------------------------------ checks
def gap_check(day_dir, brief, now):
    """Once the 09:15 one-minute bar exists: actual open vs the 09:00 GIFT estimate."""
    implied = ((brief or {}).get("lean") or {}).get("implied_open")
    prev_close = ((brief or {}).get("session") or {}).get("close")
    first = next((r for r in _rows(Path(day_dir) / "candles_1m.csv")
                  if r.get("instrument_key") == NIFTY and r["timestamp"][:10] == now.date().isoformat()
                  and r["timestamp"][11:16] == "09:15"), None)
    if not first:
        return []
    opened = _num(first["open"])
    if opened is None:
        return []
    lines = [f"NIFTY opened {opened:,.1f} at 09:15."]
    if prev_close:
        lines.append(f"Gap vs previous close {prev_close:,.1f}: {opened - prev_close:+.1f} pts "
                     f"({(opened / prev_close - 1) * 100:+.2f}%).")
    surprise = None
    if implied:
        surprise = opened - implied
        lines.append(f"09:00 brief estimated ~{implied:,.0f} from GIFT Nifty: difference {surprise:+.0f} pts.")
    big = surprise is not None and abs(surprise) >= GAP_SURPRISE_POINTS
    if big:
        lines.append("The open differs from the GIFT estimate by more than "
                     f"{GAP_SURPRISE_POINTS} pts: overnight cues are being re-priced at the open.")
    return [alert("gap", "GAP", f"NIFTY open {opened:,.0f}" + (f" ({surprise:+.0f} vs estimate)" if surprise is not None else ""),
                  "\n".join(lines), now)]


def global_check(intel_dir, baseline, now):
    """A watched market moving >= 0.5% from its level when the watcher started."""
    out = []
    latest = {}
    for r in _intel(intel_dir, "global_indices", now.date()):
        p = r.get("payload") or {}
        traded = _dt(p.get("last_trade_time"))
        if r.get("status") != "OK" or traded is None or (now - traded).total_seconds() > 1800:
            continue
        latest[p.get("instrument_key")] = (traded, p.get("last_price"))
    for key, label in GLOBAL_WATCH:
        if key not in latest or not latest[key][1]:
            continue
        if key not in baseline:
            baseline[key] = latest[key][1]                    # first live print after start
            continue
        move = (latest[key][1] / baseline[key] - 1) * 100
        if abs(move) >= GLOBAL_MOVE_PCT:
            direction = "UP" if move > 0 else "DOWN"
            out.append(alert(f"global:{key}:{direction}", "GLOBAL", f"{label} {move:+.2f}% since the open",
                             f"{label} moved {move:+.2f}% (from {baseline[key]:,.1f} to {latest[key][1]:,.1f}, "
                             f"last trade {latest[key][0]:%H:%M}). Global risk sentiment is shifting intraday.", now))
    return out


def news_check(intel_dir, started, now, seen):
    """A HIGH-importance market-wide story labelled after the watcher started."""
    out = []
    for r in _intel(intel_dir, "market_news", now.date()):
        p = r.get("payload") or {}
        at = _dt(r.get("available_at"))
        if (r.get("status") != "OK" or at is None or at < started or p.get("importance") != "HIGH"
                or p.get("scope") not in NEWS_SCOPES or p.get("nifty_impact") not in ("POSITIVE", "NEGATIVE")):
            continue
        published = _dt(p.get("published_at"))
        if published is not None and now - published > timedelta(hours=3):
            continue                                             # old story labelled late
        key = "news:" + (p.get("event_key") or p.get("headline", ""))[:80]
        if key in seen:
            continue
        out.append(alert(key, "NEWS", f"{p['nifty_impact']} news: {p.get('headline', '')[:80]}",
                         f"[{p.get('theme')}/{p.get('scope')}] {p.get('headline')}\nSource: {p.get('publisher')}, "
                         f"published {p.get('published_at') or 'unknown'}.\nLLM label (unvalidated): {p.get('rationale')}", now))
    return out


def vix_check(day_dir, now):
    snaps = [r for r in _rows(Path(day_dir) / "market_snapshots.csv")
             if r["timestamp"][:10] == now.date().isoformat() and _num(r.get("vix"))]
    if len(snaps) < 2:
        return []
    first, last = _num(snaps[0]["vix"]), _num(snaps[-1]["vix"])
    change = (last / first - 1) * 100
    out = []
    for level in VIX_JUMP_PCT:
        if change >= level:
            out.append(alert(f"vix:{level:g}", "VIX", f"India VIX +{change:.1f}% intraday",
                             f"India VIX {first:.2f} at {snaps[0]['timestamp'][11:16]} -> {last:.2f} at "
                             f"{snaps[-1]['timestamp'][11:16]} ({change:+.1f}%). Option premiums are repricing.", now))
    return out


def flow_check(bars, spot_rows, now):
    """UNTESTED observation: futures delta against the 30-minute price trend for 3 bars."""
    clean = [b for b in bars if b.get("delta_ratio") is not None and (b.get("max_gap_s") or 0) <= 10]
    if len(clean) < FLOW_BARS + 1 or len(spot_rows) < 7:
        return []
    trend = _num(spot_rows[-1]["close"]) - _num(spot_rows[-7]["close"])
    last = clean[-FLOW_BARS:]
    if trend > 0 and all(b["delta_ratio"] <= -FLOW_MIN_RATIO for b in last):
        side = "SELLING"
    elif trend < 0 and all(b["delta_ratio"] >= FLOW_MIN_RATIO for b in last):
        side = "BUYING"
    else:
        return []
    when = last[-1]["time"]
    ratios = ", ".join(format(b["delta_ratio"], "+.2f") for b in last)
    times = ", ".join(b["time"] for b in last)
    return [alert(f"flow:{when}", "FLOW", f"Order flow turned to {side} against the trend ({when})",
                  f"NIFTY moved {trend:+.0f} pts over 30 min, but futures delta ratio was {ratios} "
                  f"for bars {times}.\n"
                  "UNTESTED observation (hypothesis OF-H1, one recorded session so far): not a signal.", now)]


def entry_flow_check(day_dir, bars, now):
    """When the engine raises a paper entry alert, report whether the last three clean
    futures bars' estimated delta agreed. UNTESTED (OF-H1). On 13 Oct, measured on clean
    bars before each alert: 10:30 CALL flow agreed (+0.48), 11:20 CALL disagreed (-0.08);
    both lost. Evidence so far is mixed."""
    out = []
    clean = [b for b in bars if b.get("delta_ratio") is not None and (b.get("max_gap_s") or 0) <= 10]
    for r in _rows(Path(day_dir) / "signals.csv"):
        decision = r.get("final_decision")
        if decision not in ("BUY_CALL_ALERT", "BUY_PUT_ALERT") or r["timestamp"][:10] != now.date().isoformat():
            continue
        clock = r["timestamp"][11:16]
        prior = [b for b in clean if b["time"] < clock][-FLOW_BARS:]
        if len(prior) < FLOW_BARS:
            continue
        total = sum(b["delta_ratio"] for b in prior)
        want = 1 if decision == "BUY_CALL_ALERT" else -1
        verdict = "AGREES" if total * want > 0 else "DISAGREES"
        side = "CALL" if want > 0 else "PUT"
        ratios = ", ".join(format(b["delta_ratio"], "+.2f") for b in prior)
        out.append(alert(f"entry:{r['timestamp']}", "ENTRY_FLOW",
                         f"Engine {side} alert at {clock}: futures flow {verdict}",
                         f"The engine raised a paper {side} alert at {clock} ({r.get('selected_contract') or ''}).\n"
                         f"Futures delta ratio, last {FLOW_BARS} bars ({', '.join(b['time'] for b in prior)}): {ratios} "
                         f"(sum {total:+.2f}) -> flow {verdict} with a {side}.\n"
                         "UNTESTED observation (OF-H1). Record so far (13 Oct): one losing CALL with flow "
                         "agreeing, one with flow disagreeing. Not evidence either way.", now))
    return out


def _plan_lines(plan, funds_at):
    """Ticket text for a dry-fire order plan sized from the real balance."""
    when = f" (fetched {funds_at:%H:%M})" if funds_at else ""
    lines = [f"Your Upstox balance: " + (f"Rs {plan['funds']:,.0f}{when}" if plan["funds"] is not None else "UNKNOWN")]
    if plan["status"] != "PLANNED":
        lines.append(f"PLAN: {plan['status']} - {plan['reason']}. Engine wanted {plan['engine_lots']} lot(s).")
        return lines
    lines.append("Price/size preview only: not execution approval; account reservations and broker order state are not verified.")
    lines.append(f"PLAN for your balance: {plan['lots']} lot(s) x {plan['lot_size']} = {plan['lots'] * plan['lot_size']} units "
                 f"(engine wanted {plan['engine_lots']}; affordable within risk limit {plan['affordable_lots']}). {plan['reason']}.")
    for i, o in enumerate(plan["orders"], 1):
        price = f"limit Rs {o['price']:,.2f}" + (f", trigger Rs {o['trigger_price']:,.2f}" if o["trigger_price"] else "")
        lines.append(f"  {i}) {o['purpose']:9} {o['side']} {o['order_type']:5} qty {o['quantity']}  {price}")
    if plan["target_basis"]:
        lines.append(f"  Target price is an {plan['target_basis']}.")
    if plan["stop_trigger"] and plan["target"]:
        lines.append("  STOP_LOSS and TARGET are both sell orders for the same quantity: when one fills, cancel the other.")
    return lines


def ticket_check(day_dir, now, flow_note=None, funds=None, funds_at=None, settings=None):
    """Order tickets for the engine's PAPER trades, priced with the dry-fire layer's
    rules (marketable entry limit, broker-side protective stop, target sell, exit at the
    bid) and, when the balance is known, sized from the REAL Upstox balance.
    NOTHING IS SENT: the owner decides and places any order manually."""
    from app.execution.dryfire import (ENTRY_LIMIT_BUFFER, EXIT_LIMIT_BUFFER, STOP_LIMIT_BUFFER,
                                       Quotes, chain_delta, order_plan, round_tick)
    rows = [r for r in _rows(Path(day_dir) / "paper_trades.csv") if (r.get("opened_at") or "")[:10] == now.date().isoformat()]
    if not rows:
        return []
    chain_rows = _rows(Path(day_dir) / "option_chain.csv")
    quotes = Quotes(chain_rows)
    first, last = {}, {}
    for r in rows:
        first.setdefault(r["position_id"], r)
        last[r["position_id"]] = r
    out = []
    for pid, r in first.items():
        opened = _dt(r["opened_at"])
        qty, lots = int(_num(r.get("quantity")) or 0), int(_num(r.get("lots")) or 0)
        lot_size = qty // lots if lots else None
        quote = quotes.at(r["instrument_key"], opened) if opened else None
        fresh = quote is not None and 0 <= (opened - quote[0]).total_seconds() <= 90
        ask = quote[2] if fresh else None
        reference = ask or _num(r.get("entry_premium"))
        limit = round_tick(reference * (1 + ENTRY_LIMIT_BUFFER), up=True) if reference else None
        stop_premium = _num(r.get("stop_premium"))
        trigger = round_tick(stop_premium, up=False) if stop_premium else None
        stop_limit = round_tick(trigger * (1 - STOP_LIMIT_BUFFER), up=False) if trigger else None
        lines = [
            "ORDER TICKET - NOT SENT. Your system places no orders; act only if you decide to, in Upstox.",
            f"Paper trade {pid} opened {opened:%H:%M:%S}: {r.get('trading_symbol')} ({r.get('direction')}).",
            f"Engine's paper order: BUY LIMIT at Rs {limit:,.2f} per unit"
            + (f" (recorded ask {ask:,.2f} + 1%)" if ask else " (paper entry premium + 1%; no fresh quote)") if limit else
            "Engine's paper order: no price available",
            f"   paper size {lots} lot(s) x {lot_size} = {qty} units; cost per lot about Rs {limit * lot_size:,.0f}"
            if limit and lot_size else "",
            f"   paper stop: SELL SL trigger Rs {trigger:,.2f}, limit Rs {stop_limit:,.2f}"
            f" (risk per lot about Rs {(limit - trigger) * lot_size:,.0f} before charges)"
            if trigger and limit and lot_size else "   paper stop: no stop premium recorded",
            f"Spot plan: stop {r.get('stop')}, target1 {r.get('target1')}, target2 {r.get('target2')} (entry spot {r.get('entry_spot')}).",
        ]
        if settings is not None and opened and lot_size:
            plan = order_plan(r, quote if fresh else None, chain_delta(chain_rows, r["instrument_key"], opened),
                              funds, settings, lot_size, as_of=now)
            lines += _plan_lines(plan, funds_at)
        if flow_note and flow_note.get(r["opened_at"][:16]):
            lines.append(flow_note[r["opened_at"][:16]])
        lines.append("Evidence: the engine's 2-year backtest averages about -0.15R per trade; paper results so far "
                     "are 3 sessions. Check your balance and risk limit before acting.")
        out.append(alert(f"ticket:entry:{pid}", "TICKET",
                         f"ORDER TICKET (not sent): BUY {r.get('trading_symbol')} limit {limit:,.2f}" if limit
                         else f"ORDER TICKET (not sent): BUY {r.get('trading_symbol')}",
                         "\n".join(l for l in lines if l), now))
        final = last[pid]
        if final.get("status") == "CLOSED" and final.get("closed_at"):
            closed = _dt(final["closed_at"])
            xq = quotes.at(r["instrument_key"], closed) if closed else None
            # Exits are often intracycle stops between 5-minute chain snapshots: a quote even
            # 18 s old priced the 14-Oct 13:50 stop at 149.75 vs the real 143.65. Only a
            # near-simultaneous quote beats the live-tick paper exit price.
            bid = xq[1] if xq is not None and 0 <= (closed - xq[0]).total_seconds() <= 5 else None
            ref = bid or _num(final.get("exit_premium"))
            xlimit = round_tick(ref * (1 - EXIT_LIMIT_BUFFER), up=False) if ref else None
            action = (f"SELL LIMIT {r.get('trading_symbol')} at Rs {xlimit:,.2f}"
                      + (" (recorded bid - 2%)" if bid else " (paper exit premium - 2%)")) if xlimit \
                else "SELL: no exit price available; check the live quote"
            body = ("EXIT TICKET - NOT SENT.\n"
                    f"Paper trade {pid} closed {closed:%H:%M:%S} ({final.get('exit_reason')}), paper exit premium "
                    f"{final.get('exit_premium')}, paper net Rs {_num(final.get('total_pnl')) or 0:,.0f}.\n"
                    "If you hold this position: first CANCEL the protective SL order, then\n" + action)
            out.append(alert(f"ticket:exit:{pid}", "TICKET",
                             f"EXIT TICKET (not sent): SELL {r.get('trading_symbol')} ({final.get('exit_reason')})",
                             body, now))
    return out


# TD-v0 (owner request 2026-10-16, after the 15 Oct one-way day). Descriptive rule; T1 in
# docs/STRATEGY_LAB.md tested it on history and it FAILED as a predictor. Closed 5m bars only.
TREND_FROM, TREND_UNTIL = "10:15", "14:30"
TREND_MIN_MOVE_PCT = 0.5          # close vs day open
TREND_MAX_RETRACE = 0.35          # give-back from the day extreme, as a share of open->extreme
TREND_MIN_HOLD = 0.7              # share of closes since 09:30 beyond the opening-range edge


def trend_day(spot_rows):
    """TD-v0 state from today's closed NIFTY 5m bars: ("UP"|"DOWN", facts) or (None, facts)."""
    bars = [r for r in spot_rows if str(r.get("closed", "true")).lower() == "true"]
    if len(bars) < 4:
        return None, {}
    o, c = _num(bars[0]["open"]), _num(bars[-1]["close"])
    hi, lo = max(_num(b["high"]) for b in bars), min(_num(b["low"]) for b in bars)
    or_hi, or_lo = max(_num(b["high"]) for b in bars[:3]), min(_num(b["low"]) for b in bars[:3])
    after = [_num(b["close"]) for b in bars[3:]]
    facts = {"open": o, "close": c, "high": hi, "low": lo, "or_high": or_hi, "or_low": or_lo,
             "move_pct": (c / o - 1) * 100, "ts": bars[-1]["timestamp"], "time": bars[-1]["timestamp"][11:16]}
    for side, edge, ext in (("UP", or_hi, hi), ("DOWN", or_lo, lo)):
        sign = 1 if side == "UP" else -1
        span = (ext - o) * sign
        hold = sum(1 for x in after if (x - edge) * sign > 0) / len(after)
        retrace = (ext - c) * sign / span if span > 0 else 1.0
        if (facts["move_pct"] * sign >= TREND_MIN_MOVE_PCT and (c - edge) * sign > 0
                and retrace <= TREND_MAX_RETRACE and hold >= TREND_MIN_HOLD):
            facts.update(hold=hold, retrace=retrace)
            return side, facts
    return None, facts


def trend_check(spot_rows, now):
    """Alert once per direction per day when TD-v0 holds between 10:15 and 14:30."""
    if not (TREND_FROM <= now.strftime("%H:%M") <= TREND_UNTIL):
        return []
    side, f = trend_day(spot_rows)
    if side is None:
        return []
    closed_at = datetime.fromisoformat(f["ts"]) + timedelta(minutes=5)
    if not timedelta(0) <= now - closed_at <= timedelta(minutes=10):
        return []                                            # stale bars: never alert on old data
    edge = "opening-range high" if side == "UP" else "opening-range low"
    return [alert(f"trend:{side}", "TREND", f"TREND DAY developing: NIFTY {side} {f['move_pct']:+.2f}% ({f['time']})",
                  f"NIFTY {f['close']:,.1f} at the {f['time']} bar close, {f['move_pct']:+.2f}% from the open "
                  f"{f['open']:,.1f}. Day range {f['low']:,.1f}-{f['high']:,.1f}.\n"
                  f"{f['hold']:.0%} of 5m closes since 09:30 held beyond the {edge} "
                  f"({f['or_high'] if side == 'UP' else f['or_low']:,.1f}); give-back from the day extreme "
                  f"{f['retrace']:.0%} of the move.\n"
                  "The engine's room/chase filters usually block entries on days like this; check its "
                  "decisions before assuming it will participate.\n"
                  "TESTED AND FAILED as a predictor (T1, 2024-10..2026-01): the rule fired on 42% of days and "
                  "NIFTY then closed further in the same direction only 52% of the time (mean -3.5 pts). "
                  "It describes the move so far; it is not a signal that the trend continues.", now)]


ENGINE_STATUS_STALE_SECONDS = 120
ENGINE_CLOCK_SKEW_SECONDS = 5
ENGINE_CHECK_WINDOW = ("09:20", "15:25")
# Lane latency (a write or read that was slow), as opposed to a failed write.
LATENCY_CAUSES = ("SLOW_IO", "DEADLINE_EXCEEDED", "LANE_STUCK")
SLOW_IO_NOTE = (" Slow storage on this laptop has so far always meant low free RAM (paging): see the "
                "memory-pressure alert, or close large applications.")


def engine_health_check(status, now, streak):
    """Silent engine blindness, seen twice in a row (polls ~20 s apart).

    15 Oct: AI rate limits from 12:35 blocked every entry until the close
    (AI_REQUIRED) and nobody was told. 16 Oct: the heartbeat failed for an hour and
    the dashboard showed CLOSED. `streak` is the caller's per-condition counter."""
    clock = now.strftime("%H:%M")
    if now.weekday() >= 5 or not (ENGINE_CHECK_WINDOW[0] <= clock <= ENGINE_CHECK_WINDOW[1]):
        streak.clear()
        return []
    at = _dt((status or {}).get("timestamp"))
    found = {}
    if at is None or not -ENGINE_CLOCK_SKEW_SECONDS <= (now - at).total_seconds() <= ENGINE_STATUS_STALE_SECONDS or status.get("running") is not True:
        found["ops:engine_status"] = ("Engine status not updating",
                                      f"runtime_status.json last written {at:%H:%M:%S}" if at else "no runtime status",
                                      "The paper engine is not running, or cannot write its status (storage "
                                      "unhealthy blocks every entry). Check logs/scheduled-<day>.log.")
    else:
        safety = status.get("position_monitor", {})
        if safety and not safety.get("healthy", False):
            exposure = safety.get("exposure") or {}
            detail = (f" Exposure {exposure.get('state')}: {exposure.get('cause')} "
                      f"{', '.join(exposure.get('positions') or [])}; last stop evaluation "
                      f"{exposure.get('last_stop_evaluation_at') or 'never'}."
                      if exposure.get("state") not in (None, "FLAT", "OPEN_MONITORED") else "")
            found["ops:position_monitor"] = ("Position monitoring degraded", f"at {clock}",
                "New paper entries must remain halted. Inspect risk status and preserve position state; "
                "no stale fill is permitted." + detail)
        # rc-.10 (RW7): the risk worker died or holds a persisted critical fault.
        risk_fault = safety.get("risk_worker_fault") or {}
        if safety and (safety.get("worker_alive") is False or risk_fault.get("state") == "OPEN"):
            exposure = safety.get("exposure") or {}
            held = ", ".join(exposure.get("positions") or [])
            found["ops:risk_worker"] = (
                "CRITICAL: risk worker " + ("dead" if safety.get("worker_alive") is False else "faulted"),
                f"at {clock}",
                f"Fault {risk_fault.get('id') or 'not yet recorded'} ({risk_fault.get('cause') or 'RISK_WORKER_DEAD'}). "
                + (f"OPEN paper position {held}: exposure {exposure.get('state')} ({exposure.get('cause')}); "
                   f"last stop evaluation {exposure.get('last_stop_evaluation_at') or 'never'}. "
                   if held else "No paper position open. ")
                + "New paper entries are blocked until the owner reviews and acknowledges this fault id "
                  "(position_reconciliation.json: risk_worker_faults_acknowledged).")
        if status.get("ai_enabled") and not status.get("ai_available"):
            if (status.get("ai_recovery") or {}).get("error_category") == "QUOTA":
                # 5 Nov: credit ran out at 13:55 on 4 Nov; entries were blocked until 14:30 next day.
                found["ops:ai_no_credit"] = ("AI OUT OF CREDIT: entries blocked",
                                             f"since before {clock}",
                                             "The AI provider reports no credit remaining. With AI_REQUIRED=True every "
                                             "entry is blocked. Add credit in the provider's billing page; the engine "
                                             "retries every 15 minutes and resumes by itself, no restart needed.")
            else:
                found["ops:ai_unavailable"] = ("AI review unavailable",
                                               f"since before {clock}",
                                               "With AI_REQUIRED=True every entry is blocked until the AI provider "
                                               "recovers (15 Oct: 12:35-15:40, rate limits). Check API credit/limits.")
        subsystems = (status.get("operational_health") or {}).get("subsystems") or {}
        if status.get("storage_healthy") is False:
            journal = subsystems.get("journal") or {}
            # 27 Oct: name the cause; a slow write (latency) is not a failed write.
            cause = journal.get("cause") or journal.get("lane_fault") or ""
            found["ops:storage_unhealthy"] = ("Engine storage unhealthy",
                                              f"at {clock}", "Entries are blocked while storage is unhealthy."
                                              + (f" Cause {cause}." if cause else "")
                                              + (SLOW_IO_NOTE if cause in LATENCY_CAUSES else ""))
        # rc-.9: the engine's alert outbox (its own emails) is faulted. This alert is
        # sent by the watcher's own notifier, never through that outbox.
        outbox = subsystems.get("outbox") or {}
        if outbox.get("healthy") is False:
            episode = outbox.get("episode")
            cause = outbox.get("cause") or "UNHEALTHY"
            # 27 Oct: with no storage-fault episode and nothing lost, a latency cause means
            # emails are slower, not lost; say so instead of "may be lost".
            slow_only = not episode and cause in LATENCY_CAUSES and not outbox.get("lost") and not outbox.get("unstored")
            found["ops:outbox_unhealthy"] = (
                "Alert outbox " + (outbox.get("state") or "DEGRADED").lower(), f"at {clock}",
                f"Cause {cause}"
                + (f"; storage-fault episode {episode} ({outbox.get('unstored', 0)} unstored, "
                   f"{outbox.get('lost', 0)} lost notices)" if episode else "")
                + (". No notice is lost or unstored: engine emails are delayed, not lost. New paper entries "
                   "are blocked until outbox writes complete normally for 60 s." + SLOW_IO_NOTE if slow_only else
                   ". Engine emails may be delayed or lost and new paper entries are blocked. "
                   "Inspect <DATA_DIR>/alert_outbox/storage_fault.state; sent by the watcher directly."))
    for key in list(streak):
        if key not in found:
            del streak[key]
    out = []
    for key, (title, when, why) in found.items():
        streak[key] = streak.get(key, 0) + 1
        if streak[key] >= 2:
            out.append(alert(key, "OPS", f"ENGINE BLIND: {title} ({when})", why, now))
    return out


def outbox_fault_check(data_dir, now):
    """rc-.9 (OF9): read the engine outbox's durable storage-fault record directly,
    independent of runtime_status.json and of the outbox itself. An OPEN or
    unreadable record is a critical alert, once per episode (the key carries its id)."""
    path = Path(data_dir) / "alert_outbox" / "storage_fault.state"
    if not path.exists():
        return []
    try:
        episode = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(episode, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return [alert("ops:outbox_storage_fault:unreadable", "OPS",
                      "CRITICAL: engine alert-outbox fault record unreadable",
                      f"{path} cannot be read. Treat engine notifications as unreliable; the engine keeps "
                      "new paper entries blocked until this is reconciled.", now)]
    if episode.get("state") != "OPEN":
        return []
    causes = ", ".join(f"{k} x{v}" for k, v in sorted((episode.get("causes") or {}).items()))
    lost = [item.get("subject") or item.get("id") for item in episode.get("lost") or [] if isinstance(item, dict)]
    return [alert(f"ops:outbox_storage_fault:{episode.get('id')}", "OPS",
                  "CRITICAL: engine alert-outbox storage fault",
                  f"Episode {episode.get('id')} OPEN since "
                  f"{datetime.fromtimestamp(float(episode.get('opened_at') or 0), now.tzinfo):%Y-%m-%d %H:%M:%S}; "
                  f"causes {causes or episode.get('first_cause')}; unstored "
                  f"{len(episode.get('unpersisted') or [])}; lost {len(lost)}"
                  + (f" ({'; '.join(str(s) for s in lost[:5])})" if lost else "")
                  + ". Engine emails may be lost; new paper entries stay blocked until it is resolved "
                    "(probe-verified, or the owner acknowledges this id in position_reconciliation.json "
                    "under outbox_storage_faults_acknowledged).", now)]


def risk_fault_check(data_dir, now):
    """rc-.10 (RW7): read the durable risk-worker fault record directly (independent of
    runtime_status.json). OPEN or unreadable is a critical alert, once per fault id."""
    path = Path(data_dir) / "risk_worker_fault.json"
    if not path.exists():
        return []
    try:
        fault = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(fault, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return [alert("ops:risk_worker_fault:unreadable", "OPS", "CRITICAL: risk-worker fault record unreadable",
                      f"{path} cannot be read. The engine treats it as an unresolved critical fault and keeps new "
                      "paper entries blocked.", now)]
    if fault.get("state") != "OPEN":
        return []
    seen = fault.get("exposure_at_fault") or {}
    return [alert(f"ops:risk_worker_fault:{fault.get('id')}", "OPS", "CRITICAL: risk-worker fault",
                  f"Fault {fault.get('id')} ({fault.get('cause')}) since {fault.get('first_at')}: "
                  f"{fault.get('exception') or 'no exception text'}. Exposure at fault {seen.get('state')} "
                  f"{', '.join(seen.get('positions') or [])}. New paper entries stay blocked until the owner "
                  "acknowledges this id under risk_worker_faults_acknowledged in position_reconciliation.json.", now)]


MEMORY_WINDOW = ("08:30", "15:30")
MEMORY_LOW_MB = 1024              # sustained free RAM below this: warn
MEMORY_SEVERE_MB = 500            # below this: the 27 Oct stall level (engine gaps, SLOW_IO)
MEMORY_PERSIST_SECONDS = 120


def memory_check(now, seen, holidays=(), read=None, top=None):
    """Weekdays 08:30-15:30: free physical RAM stayed low (27 Oct).

    On 26-27 Oct the 8 GB laptop ran at 90-97% memory load with other applications
    committing ~21 GB; paging stalled every engine thread (risk-worker gaps, SLOW_IO
    storage, feed timeouts) and new entries stayed blocked most of the session. The
    trading processes used ~0.4 GB. One email per level per day once the level has
    persisted MEMORY_PERSIST_SECONDS, naming the largest applications (names only).
    `seen` is the caller's per-day {level: first-seen ISO time}. Report only: it never
    closes applications or changes engine gating."""
    from app.utils.gap_probe import memory, top_processes
    read, top = read or memory, top or top_processes
    clock = now.strftime("%H:%M")
    if now.weekday() >= 5 or now.date().isoformat() in holidays or not MEMORY_WINDOW[0] <= clock <= MEMORY_WINDOW[1]:
        return []
    available = read().get("available_mb")
    if available is None:
        return []
    levels = {"low"} if available < MEMORY_LOW_MB else set()
    if available < MEMORY_SEVERE_MB:
        levels.add("severe")
    for level in list(seen):
        if level not in levels:
            del seen[level]                                  # recovered: a new episode restarts the clock
    out = []
    for level in sorted(levels):
        first = datetime.fromisoformat(seen.setdefault(level, now.isoformat()))
        if (now - first).total_seconds() < MEMORY_PERSIST_SECONDS:
            continue
        apps = "; ".join(f"{name} {mb / 1024:.1f} GB" + (f" ({count} processes)" if count > 1 else "")
                         for name, count, mb in top(6))
        body = (f"Free RAM {available} MB, below {MEMORY_SEVERE_MB if level == 'severe' else MEMORY_LOW_MB} MB "
                f"since {first:%H:%M}.\nLargest applications by committed memory: {apps or 'unavailable'}.\n"
                "When RAM runs out Windows pages to disk and every engine thread stalls: risk-worker gaps, "
                "SLOW_IO storage and feed timeouts, with new paper entries blocked (26-27 Oct). Close applications "
                "not needed for trading (editors, AI desktop apps, browser tabs) and aim for more than 1.5 GB free. "
                "Positions and their stops are unaffected by this alert.")
        out.append(alert(f"ops:memory_pressure:{level}", "OPS",
                         f"{'LOW MEMORY' if level == 'low' else 'CRITICAL: VERY LOW MEMORY'}: {available} MB free "
                         f"({clock})", body, now))
    return out


PREMARKET_WINDOW = ("07:30", "09:05")
PREMARKET_REMINDER_FROM = "08:40"
PREMARKET_PERSIST_SECONDS = 300


def premarket_source_check(intel_dir, now, seen, holidays=()):
    """Weekday 07:30-09:05: the token or the collector is down before the brief and engine.

    Passive: reads collector_status.json only (no broker request, no token read).
    AUTH_REQUIRED = an Upstox source was refused with HTTP 401 (renew the token);
    SOURCES_DOWN = no fresh collector heartbeat. A state must persist 5 minutes; at most
    one email per state plus one reminder from 08:40 if it is still unresolved.
    `seen` is the caller's per-day {state: first-seen ISO time}."""
    from app.reports.morning_brief import AUTH_REQUIRED, SOURCES_DOWN, source_health
    clock = now.strftime("%H:%M")
    if (now.weekday() >= 5 or now.date().isoformat() in holidays
            or not PREMARKET_WINDOW[0] <= clock <= PREMARKET_WINDOW[1]):
        return []
    health = source_health(intel_dir, now)
    bad = {h["state"] for h in health["sources"].values()} & {AUTH_REQUIRED, SOURCES_DOWN}
    for state in list(seen):
        if state not in bad:
            del seen[state]                                  # resolved: a new episode restarts the clock
    out = []
    for state in sorted(bad):
        first = datetime.fromisoformat(seen.setdefault(state, now.isoformat()))
        if (now - first).total_seconds() < PREMARKET_PERSIST_SECONDS:
            continue
        names = sorted(n for n, h in health["sources"].items() if h["state"] == state)
        action = ("Renew the Upstox token now (python main.py login). The collector reads the new token "
                  "on its next poll; the engine starts at 09:05." if state == AUTH_REQUIRED else
                  "The intel collector is not reporting. The watcher restarts it automatically; if this "
                  "persists, run scripts/start_background.ps1 and check collector_errors.log.")
        body = (f"{state} since {first:%H:%M} for: {', '.join(names)}.\n{action}\n"
                "Without these sources the 09:00 brief makes no gap call and shows the sources as down.")
        key = f"ops:premarket:{state}" + (":reminder" if clock >= PREMARKET_REMINDER_FROM else "")
        out.append(alert(key, "OPS", f"PRE-MARKET: {state.replace('_', ' ')} ({len(names)} sources)", body, now))
    return out


# rc-.44: the Windows task runs the gate at these times (scripts/install_preopen_gate_task.ps1).
GATE_RUN_TIMES = ("08:50", "09:05", "09:20", "09:35", "09:50", "10:05", "10:20")
GATE_WATCH_WINDOW = ("08:51", "10:45")
GATE_MISSING_AFTER = "08:57"      # the 08:50 run normally finishes in seconds (10-minute task limit)
GATE_ACTIONS = {
    "funds": "Add funds to the Upstox account (the detail shows what one lot needs).",
    "auth": "Approve the Upstox login on the phone (token not valid).",
    "broker_flat": "A position or working order is open in the account: the gate needs it flat.",
    "order_route": "The order tunnel / static-IP route is down (task NiftyOrderTunnel).",
    "release": "The live code differs from the deployed release: do not trade; check the release.",
    "repricing_off": "Entry repricing is enabled in .env; the gate requires it OFF.",
    "reconciliation": "Today's live record is halted or has an open trade, or data is not writable.",
}


def _gate_next_run(after_clock):
    return next((t for t in GATE_RUN_TIMES if t > after_clock), None)


GATE_LAST_RESULT_BY = "10:31"     # the 10:20 run's result, at the latest (10-minute task limit)
_FUNDS_DETAIL = re.compile(r"needs ~Rs ([0-9][0-9,]{0,9}): funds (cover|DO NOT cover) it; (within|ABOVE) allocation")
_FLAT_DETAIL = re.compile(r"non-zero positions ([0-9]{1,3}), working orders ([0-9]{1,3})")


def _gate_detail(name, check):
    """Codex 18 Nov (round 2): no artifact text is copied into an email. Only typed values parsed
    from the gate's own formats are shown (the cost of one lot, position/order counts); every
    other check is described by fixed text, the full detail stays in logs\\preopen_gate.log."""
    detail = check.get("detail") if isinstance(check, dict) else None
    detail = detail if isinstance(detail, str) else ""
    if name == "funds":
        found = _FUNDS_DETAIL.search(detail)
        if found:
            return (f"one lot needs about Rs {found.group(1)}; funds "
                    f"{'cover' if found.group(2) == 'cover' else 'do NOT cover'} it; "
                    f"{'within' if found.group(3) == 'within' else 'ABOVE'} the allocation")
    if name == "broker_flat":
        found = _FLAT_DETAIL.search(detail)
        if found:
            return f"{found.group(1)} open position(s), {found.group(2)} working order(s)"
    return "failed (full detail in logs\\preopen_gate.log)"


def preopen_gate_check(data_dir, now, sent, holidays=(), verify=None, live=True):
    """rc-.44 (owner, 18 Nov): say at once when today's pre-open gate blocks real trading.

    On 17 and 18 Nov the 08:50/09:20 gate FAILED on funds and nobody knew until a real entry was
    skipped (09:40 on 18 Nov). Weekdays 08:51-10:45, reading data/<day>/preopen_gate.json only:
    * no artifact by 08:57: the gate did not run (laptop asleep, task missing);
    * FAIL: the failed checks, what fixes each one and the next automatic retry; one alert per
      distinct set of failed checks, and one more when the last retry (10:20) still fails;
    * a PASS the engine would reject (verify() returns a reason): real trading is still OFF;
    * a valid PASS after any of those alerts: real trading is ON again.
    `sent` is the watcher's per-day {key: time}. Report only: never runs the gate, never writes
    the artifact, never touches orders or LIVE_STOP. Never raises (a bad read is reported)."""
    clock = now.strftime("%H:%M")
    day = now.date().isoformat()
    if (not live or now.weekday() >= 5 or day in holidays
            or not GATE_WATCH_WINDOW[0] <= clock <= GATE_WATCH_WINDOW[1]):
        return []
    path = Path(data_dir) / day / "preopen_gate.json"
    off = "Real trading is OFF until the gate passes; paper trading continues."
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    except (OSError, ValueError):
        document = "unreadable"
    payload = document.get("payload") if isinstance(document, dict) else None
    if document is None or (isinstance(payload, dict) and payload.get("day") != day):
        if clock < GATE_MISSING_AFTER:
            return []
        nxt = _gate_next_run(clock)
        return [alert("ops:preopen_gate:missing", "OPS", f"PRE-OPEN GATE DID NOT RUN by {clock}: real trading OFF",
                      f"No pre-open gate result for {day} (task Nifty50-PreOpen-Gate, 08:50). Laptop asleep at 08:50, "
                      f"or the task is missing/disabled. {off} "
                      + (f"Next automatic retry {nxt}." if nxt else "No automatic retry is left today."), now)]
    if not isinstance(payload, dict):
        return [alert("ops:preopen_gate:unreadable", "OPS", "PRE-OPEN GATE RESULT UNREADABLE: real trading OFF",
                      f"{path} cannot be read as a gate result. {off} The next retry rewrites it.", now)]
    status = payload.get("status")
    created = _dt(payload.get("created_at"))
    made = created.strftime("%H:%M") if created else clock
    if status == "PASS":
        try:
            reason = verify() if verify else None
        except Exception as error:                       # verification failing = not accepted
            reason = f"verification error {type(error).__name__}"
        if reason is None:
            if not any(k.startswith("ops:preopen_gate:") and k != "ops:preopen_gate:pass" for k in sent):
                return []                                    # never failed today: no news
            stop = (Path(data_dir) / "LIVE_STOP").exists()
            return [alert("ops:preopen_gate:pass", "OPS",
                          f"PRE-OPEN GATE PASS at {made} (signed result valid)" + (" but LIVE_STOP present" if stop else ""),
                          f"Today's gate passed at {made} after the earlier alert, and the signed result validates "
                          "against the code on disk. An engine started on that code (deploys happen only between "
                          "sessions) accepts real entries on its next signal, within the usual limits; an engine "
                          "left running across a deploy keeps rejecting it. The engine's own record "
                          "(live_orders.jsonl) is the confirmation."
                          + (" data\\LIVE_STOP is present, so real entries are STILL BLOCKED until the owner removes it."
                             if stop else ""), now)]
        return [alert("ops:preopen_gate:invalid", "OPS", "PRE-OPEN GATE PASS NOT ACCEPTED: real trading OFF",
                      f"Today's artifact says PASS ({made}) but the engine's check rejects it: "
                      f"{''.join(ch for ch in str(reason) if ch.isprintable())[:160]}. {off}", now)]
    checks = payload.get("checks") if isinstance(payload.get("checks"), dict) else {}
    # Codex 18 Nov: names come from the known check list only (the artifact is untrusted text);
    # any other failed or malformed entry is counted as "other".
    failed = sorted({name if name in GATE_ACTIONS else "other" for name, c in checks.items()
                     if not (isinstance(c, dict) and c.get("ok") is True)})
    names = "+".join(failed) or "unknown"
    lines = [f"{name}: {_gate_detail(name, checks.get(name))}" for name in failed if name in GATE_ACTIONS]
    if "other" in failed:
        lines.append("other: an unrecognised or malformed check entry")
    actions = [GATE_ACTIONS[name] for name in failed if name in GATE_ACTIONS]
    # Codex 18 Nov (round 2): "final" only once the last run's result is observed, or after the
    # time by which it must have finished; a late poll never announces a retry already passed.
    observed = made >= GATE_RUN_TIMES[-1]
    final = observed or clock >= GATE_LAST_RESULT_BY
    nxt = None if final else _gate_next_run(max(made, clock))
    if observed:
        tail = ("No automatic retry is left today: real trading stays OFF for the rest of the day. "
                "Paper trading continues. Only a manual run of scripts\\preopen_gate.py can still issue a PASS.")
    elif final:
        # Codex round 3: StartWhenAvailable can start a missed 10:20 run later (after a wake).
        tail = (f"The {GATE_RUN_TIMES[-1]} retry has left no result by {GATE_LAST_RESULT_BY} (laptop asleep or "
                "task delayed); no further retry is scheduled. Real trading stays OFF unless a delayed run "
                "passes (you would get a PASS alert). Paper trading continues.")
    elif nxt:
        tail = f"Next automatic retry {nxt}; it picks up a fix by itself (no restart needed)."
    else:
        tail = f"The last automatic retry ({GATE_RUN_TIMES[-1]}) is running; its result follows."
    return [alert(f"ops:preopen_gate:fail:{names}" + (":final" if final else ""), "OPS",
                  f"PRE-OPEN GATE FAIL ({names.replace('+', ', ')}) at {made}: real trading OFF"
                  + (" for today" if final else (f", retry {nxt}" if nxt else "")),
                  "\n".join(lines + actions + [off, tail, "The gate never touches orders or LIVE_STOP."]), now)]


def institutional_check(intel_dir, today, now):
    """Evening: today's FII and DII cash figures once both are stored."""
    found = {}
    for r in _intel(intel_dir, "institutional_flows", now.date()):
        p = r.get("payload") or {}
        if p.get("session_date") == today.isoformat() and r.get("collection_mode") == "LIVE":
            found[(p.get("kind"), p.get("segment"))] = p
    fii, dii = found.get(("FII", "NSE_EQ|CASH")), found.get(("DII", "NSE_EQ|CASH"))
    if not fii or not dii:
        return []
    fut = found.get(("FII", "NSE_FO|INDEX_FUTURES"))
    lines = [f"FII cash net {fii['net_amount']:+,.0f} cr | DII cash net {dii['net_amount']:+,.0f} cr ({today})."]
    if fut:
        total = (fut.get("total_long_contracts") or 0) + (fut.get("total_short_contracts") or 0)
        if total:
            lines.append(f"FII index futures {fut['total_long_contracts']:,} long / {fut['total_short_contracts']:,} short "
                         f"= {fut['total_long_contracts'] / total:.0%} long.")
    lines.append("Context only: pre-registered studies FD1-FD5 found no next-day predictive value.")
    return [alert("fii_dii", "FII_DII", f"FII {fii['net_amount']:+,.0f} cr / DII {dii['net_amount']:+,.0f} cr today",
                  "\n".join(lines), now)]


# ------------------------------------------------------------------ throttle
COOLDOWN = {"GLOBAL": timedelta(minutes=60), "NEWS": timedelta(minutes=20), "FLOW": timedelta(minutes=45),
            "VIX": timedelta(minutes=30), "GAP": timedelta(0), "FII_DII": timedelta(0),
            "ENTRY_FLOW": timedelta(0), "TICKET": timedelta(0), "OPS": timedelta(0),
            "TREND": timedelta(0)}


# Never crowded out by the cap: the evening summary, and the per-trade flow check
# (on 14 Oct the 13:50 entry check was suppressed after 3 FLOW + 3 NEWS alerts used the cap).
CAP_EXEMPT = ("FII_DII", "ENTRY_FLOW", "TICKET", "OPS", "TREND")
KIND_DAILY_MAX = {"FLOW": 2, "TREND": 2}


def admit(candidates, state, now, daily_cap):
    """Alerts allowed to send now: unseen key, kind out of cooldown, under the per-kind
    and overall daily caps. CAP_EXEMPT kinds bypass the overall cap."""
    out = []
    per_kind = state.setdefault("per_kind", {})
    for a in candidates:
        if a["key"] in state["sent"]:
            continue
        last = state["last_by_kind"].get(a["kind"])
        if last and now - datetime.fromisoformat(last) < COOLDOWN.get(a["kind"], timedelta(0)):
            continue
        if per_kind.get(a["kind"], 0) >= KIND_DAILY_MAX.get(a["kind"], 10**6):
            continue
        exempt = a["kind"] in CAP_EXEMPT
        if not exempt and state["count"] >= daily_cap:
            continue
        state["sent"][a["key"]] = now.isoformat()
        state["last_by_kind"][a["kind"]] = now.isoformat()
        per_kind[a["kind"]] = per_kind.get(a["kind"], 0) + 1
        if not exempt:
            state["count"] += 1
        out.append(a)
    return out
