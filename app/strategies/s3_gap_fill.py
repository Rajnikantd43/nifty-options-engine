"""S3 small-gap fill — paper-only FORWARD test on live data.

SIGNAL rules are frozen exactly as registered in docs/STRATEGY_LAB.md (section 4,
S3; round 2, V-BUY). Do not edit them here: a changed rule is a new strategy
with a new ID. The EXECUTION protocol (how a live observation is recorded) is
versioned separately in EXECUTION_PROTOCOL; it was tightened after the Codex
review of 2026-10-09 without touching the signal.

    gap      = today's 09:15 open / previous session's 15:25 close - 1
    trigger  : 0.2% <= |gap| < 0.6%, evaluated at the close of the 09:25 bar
    up gap   + 09:25 close < day open  -> SHORT (buy ATM PE) toward prev close
    down gap + 09:25 close > day open  -> LONG  (buy ATM CE) toward prev close
    stop     : day's high (short) / low (long) so far, +/- 0.25 x ATR(14, Wilder)
    target   : previous close; skip if it is closer than 0.5 x risk
    exit     : first later bar touching stop (stop wins ties) or target, else the
               close of the 15:10 bar
    vehicle  : one lot of the ATM option on the nearest expiry >= tomorrow

Execution protocol S3-exec-v2:

* Reference data must be complete: the 09:15, 09:20 and 09:25 bars, the previous
  session's 15:25 bar, and >= MIN_ATR_BARS regular bars for ATR. Otherwise the
  day is NO_DATA (not NO_SIGNAL).
* The option must be on the nearest listed expiry >= tomorrow, checked against
  the broker's expiry list; otherwise the trade is UNAVAILABLE for pricing (the
  index path is still recorded).
* Entry fills at the live ASK only within FILL_WINDOW of 09:30:00; later is
  MISSED. The exit path starts with the 09:30 bar, which therefore contains at
  most FILL_WINDOW of pre-fill prices: a registered approximation.
* Exits fill at the live BID. Missing intermediate bars are counted. An exit
  priced more than TIMELY_MINUTES after its bar closed, after missing bars, or
  after a recovery is DELAYED; the 15:20 fallback without a 15:10 bar is
  UNOBSERVED with unknown delay. Only TIMELY exits enter the running tally.
* The append-only journal (s3_forward.csv) is the source of truth. The state
  file is a cache written atomically; if it is unreadable or contradicts the
  journal, the tracker reconciles from the journal or fails closed for the day.
  It never enters twice.
"""

import csv
import json
import os
import time
from datetime import date, datetime, time as dtime, timedelta

from app.positions import charges
from app.storage.csv_store import S3_FORWARD_HEADER
from app.utils.logging import get_logger
from app.utils.time_utils import IST, require_aware

LOGGER = get_logger("s3_forward")

STRATEGY_ID = "S3"
RULES_VERSION = "S3-round2-VBUY-2026-10-09"
EXECUTION_PROTOCOL = "S3-exec-v2-2026-10-09"
GAP_MIN, GAP_MAX = 0.002, 0.006
OPENING_BARS = (dtime(9, 15), dtime(9, 20), dtime(9, 25))
DECISION_BAR = dtime(9, 25)
DECISION_AT = dtime(9, 30)
PREVIOUS_CLOSE_BAR = dtime(15, 25)
EXIT_BAR = dtime(15, 10)
FIRST_BAR, LAST_BAR = dtime(9, 15), dtime(15, 25)
STOP_ATR = 0.25
MIN_REWARD_SHARE = 0.5
STRIKE_STEP = 50
MIN_ATR_BARS = 150
FILL_WINDOW = timedelta(seconds=60)
TIMELY_MINUTES = 2.0
# OneDrive can lock files briefly (seen 2026-10-09); retry before giving up.
SAVE_RETRY_SECONDS = (0.25, 0.5, 1.0)
OPEN_STATUSES = ("OPEN", "OPEN_UNPRICED")

FILE = "s3_forward.csv"
HEADER = S3_FORWARD_HEADER

# Paired forward hypothesis S3-LTP (registered 2026-10-10 with Codex's conditions):
# identical to S3 except ONE input — the previous-close reference is the close of
# the 15:10 bar, the last continuous-trading bar since NSE's closing auction began
# (2026-08-03). ATR handling, execution protocol and fields are identical. It is
# research only: silent (no emails), never a replacement for S3, no promotion.
LAST_CONTINUOUS_BAR = dtime(15, 10)
VARIANTS = {
    "S3": dict(file=FILE, state="s3_state.json", reference=PREVIOUS_CLOSE_BAR,
               rules=RULES_VERSION, email=True),
    "S3-LTP": dict(file="s3ltp_forward.csv", state="s3ltp_state.json",
                   reference=LAST_CONTINUOUS_BAR, rules="S3LTP-round2-VBUY-2026-10-10",
                   email=False),
}
# The paired forward start date and the no-early-selection rule are registered in
# docs/STRATEGY_LAB.md (app code carries no date literals; tests/test_safety.py).


def _clock(candle):
    return candle.start.timetz().replace(tzinfo=None)


def _regular(candle):
    return candle.closed and candle.interval_minutes == 5 and FIRST_BAR <= _clock(candle) <= LAST_BAR


# --------------------------------------------------------------- pure rules

def session_bars(candles, day):
    """Closed regular-session 5-minute bars of `day`, unique and in order."""
    unique = {c.start: c for c in candles if _regular(c) and c.start.date() == day}
    return [unique[key] for key in sorted(unique)]


def previous_close(candles, day, bar=PREVIOUS_CLOSE_BAR):
    """Close of the previous session's `bar` (default 15:25), or None if missing."""
    earlier = sorted({c.start.date() for c in candles if _regular(c) and c.start.date() < day})
    if not earlier:
        return None
    last_bar = next((c for c in candles if _regular(c) and c.start.date() == earlier[-1]
                     and _clock(c) == bar), None)
    return None if last_bar is None else last_bar.close


def wilder_atr(candles, until, period=14):
    """Wilder ATR over all regular-session 5m bars up to and including `until`."""
    bars = sorted({c.start: c for c in candles if _regular(c) and c.start <= until}.values(),
                  key=lambda c: c.start)
    atr, previous = None, None
    for bar in bars:
        tr = bar.high - bar.low if previous is None else max(
            bar.high - bar.low, abs(bar.high - previous), abs(bar.low - previous))
        atr = tr if atr is None else (atr * (period - 1) + tr) / period
        previous = bar.close
    return atr


def reference_problem(candles, day, bar=PREVIOUS_CLOSE_BAR):
    """Why the reference data is incomplete for `day`, or None when it is complete."""
    today = {_clock(b) for b in session_bars(candles, day)}
    missing = [f"{t:%H:%M}" for t in OPENING_BARS if t not in today]
    if missing:
        return f"missing opening bar(s) {', '.join(missing)}"
    if previous_close(candles, day, bar) is None:
        return f"previous session's {bar:%H:%M} bar missing"
    decision = datetime.combine(day, DECISION_BAR, IST)
    warm = sum(1 for c in candles if _regular(c) and c.start <= decision)
    if warm < MIN_ATR_BARS:
        return f"only {warm} bars for ATR (need {MIN_ATR_BARS})"
    return None


def decide(today, prev_close, atr):
    """Entry decision at the 09:25 bar close. Returns (signal dict | None, reason)."""
    decision = next((i for i, b in enumerate(today) if _clock(b) == DECISION_BAR), None)
    if decision is None:
        return None, "no 09:25 bar"
    if prev_close is None or prev_close <= 0 or atr is None:
        return None, "no previous close or ATR"
    opening = today[0].open
    gap = opening / prev_close - 1
    if not GAP_MIN <= abs(gap) < GAP_MAX:
        return None, f"gap {gap * 100:+.2f}% outside 0.2-0.6%"
    so_far = today[:decision + 1]
    close = today[decision].close
    if gap > 0 and close < opening:
        direction, stop = -1, max(b.high for b in so_far) + STOP_ATR * atr
    elif gap < 0 and close > opening:
        direction, stop = 1, min(b.low for b in so_far) - STOP_ATR * atr
    else:
        return None, f"gap {gap * 100:+.2f}% did not stall by 09:25"
    risk = abs(close - stop)
    if (prev_close - close) * direction < MIN_REWARD_SHARE * risk:
        return None, "target closer than 0.5 x risk"
    return dict(direction=direction, gap=gap, entry=close, stop=stop, target=prev_close,
                risk=risk, bar=today[decision].start), "signal"


def check_exit(direction, stop, target, bar):
    """(reason, index level) if this bar exits the position, else None."""
    if direction > 0:
        if bar.low <= stop:
            return "STOP", min(bar.open, stop)
        if bar.high >= target:
            return "TARGET", target
    else:
        if bar.high >= stop:
            return "STOP", max(bar.open, stop)
        if bar.low <= target:
            return "TARGET", target
    if _clock(bar) >= EXIT_BAR:
        return "TIME", bar.close
    return None


def nearest_expiry_from_tomorrow(expiries, day):
    floor = (day + timedelta(days=1)).isoformat()
    later = sorted(e for e in expiries if e >= floor)
    return later[0] if later else None


def _f(value):
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------- tracker

EMAIL_STATUSES = ("OPEN", "OPEN_UNPRICED", "CLOSED", "UNPRICED", "ERROR")
RULE = "=" * 44


def _n(value, digits=2):
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "n/a"


def email_for(row: dict) -> tuple[str, str]:
    """Subject and body for an S3 journal row. Paper only, stated in both."""
    status, day = row.get("status", ""), row.get("day", "")
    side = row.get("direction", "")
    option = f"{_n(row.get('strike'), 0)} {row.get('option_type', '')}".strip()
    if status in ("OPEN", "OPEN_UNPRICED"):
        subject = f"[PAPER][S3 FORWARD] Entry {side} - buy {option} ({day})"
        lines = [RULE, "S3 FORWARD TEST - PAPER ENTRY", RULE, "",
                 f"Day:          {day}  decided 09:30 (fill lag {row.get('fill_lag_seconds') or 'n/a'} s)",
                 f"Signal:       gap {row.get('gap_pct')}% stalled at 09:25 -> {side}",
                 f"Option:       BUY 1 lot ({row.get('lot_size') or 'n/a'}) {option}, expiry {row.get('expiry')}",
                 f"Paper fill:   ask {_n(row.get('entry_fill'))}  (bid {_n(row.get('entry_bid'))}, "
                 f"LTP {_n(row.get('entry_ltp'))})",
                 "",
                 f"NIFTY entry:  {_n(row.get('entry_index'))}",
                 f"Stop:         {_n(row.get('stop'))}",
                 f"Target:       {_n(row.get('target'))}  (previous close)",
                 f"Risk:         {_n(row.get('risk_points'), 1)} index points",
                 "Exit:         first of stop / target, else 15:10 bar close"]
        if status == "OPEN_UNPRICED":
            lines += ["", f"NOT PRICED: {row.get('reason')}"]
    elif status in ("CLOSED", "UNPRICED"):
        net = row.get("net")
        result = (f"Rs {float(net):+,.0f} net" if net not in (None, "") else "unpriced")
        subject = f"[PAPER][S3 FORWARD] Exit {row.get('exit_reason')} - {result} ({day})"
        lines = [RULE, "S3 FORWARD TEST - PAPER EXIT", RULE, "",
                 f"Day:          {day}   {side} {option}",
                 f"Exit reason:  {row.get('exit_reason')} at NIFTY {_n(row.get('exit_index'))}",
                 f"Exit quality: {row.get('exit_quality') or 'n/a'} (priced "
                 f"{row.get('pricing_delay_min') or '?'} min after the bar closed)",
                 f"Paper fills:  bought {_n(row.get('entry_fill'))}, sold {_n(row.get('exit_fill'))}",
                 f"Gross:        Rs {_n(row.get('gross'), 0)}",
                 f"Charges:      Rs {_n(row.get('charges'), 0)}",
                 f"Net:          {result}"]
    else:
        subject = f"[PAPER][S3 FORWARD] ERROR - tracker stopped for {day}"
        lines = [RULE, "S3 FORWARD TEST - ERROR", RULE, "", f"Day: {day}",
                 f"Reason: {row.get('reason')}", "No entry will be made today."]
    lines += ["", "Rules frozen (docs/STRATEGY_LAB.md). Forward evidence only:",
              "no conclusion before 30 weeks. PAPER TRADE ONLY - no order placed.", RULE]
    return subject, "\n".join(lines)


class S3ForwardTracker:
    """Applies S3 to live cycles and records one outcome per session."""

    def __init__(self, settings, notify=None, variant="S3"):
        config = VARIANTS[variant]
        self.settings = settings
        self.variant = variant
        self.file, self.state_name = config["file"], config["state"]
        self.reference, self.rules = config["reference"], config["rules"]
        self.enabled = settings.s3_forward_enabled
        # Emails only for the primary S3; the paired S3-LTP is silent research.
        self.notify = notify if config["email"] else None
        self._state = None

    # ------------------------------------------------------- journal & state

    def _journal(self, store, day):
        """Today's journal rows. A read failure RAISES (the cycle is skipped and
        retried) instead of looking like an empty journal, which would wrongly
        fail the day closed (audit 2026-10-10 #7)."""
        path = store.path(self.file)
        if not path.exists():
            return []
        last = None
        for delay in (0.0, *SAVE_RETRY_SECONDS):
            time.sleep(delay)
            try:
                with open(path, newline="", encoding="utf-8") as handle:
                    return [r for r in csv.DictReader(handle) if r.get("day") == day.isoformat()]
            except OSError as error:
                last = error
        raise OSError(f"S3 journal unreadable: {type(last).__name__}")

    def _load(self, store, day):
        """Reconcile cached state with the append-only journal; fail closed."""
        if self._state is not None and self._state.get("day") == day.isoformat():
            return self._state
        rows = self._journal(store, day)
        cached, unreadable = None, False
        path = store.root / self.state_name
        if path.exists():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(cached, dict):          # audit #8
                    raise ValueError("state is not an object")
                if cached.get("day") != day.isoformat():
                    cached = None
            except (OSError, ValueError):
                cached, unreadable = None, True
        finals = [r for r in rows if r.get("status") not in OPEN_STATUSES]
        opened = [r for r in rows if r.get("status") in OPEN_STATUSES]
        if finals:
            state = {"day": day.isoformat(), "status": "DONE"}
        elif opened:
            state = self._from_journal(opened[-1], day)
            if cached and cached.get("status") == "OPEN" and cached.get("last_bar"):
                state["last_bar"] = cached["last_bar"]
                state["missing_bars"] = cached.get("missing_bars", 0)
            else:
                state["recovered"] = True      # re-scan the path from the decision bar
        elif cached and cached.get("status") == "PENDING_WRITE" and cached.get("pending"):
            state = cached            # a final row still waiting to be written: retry it
        elif unreadable or (cached and cached.get("status") != "WAITING"):
            # The cache claims progress the journal does not show: fail closed.
            state = {"day": day.isoformat(), "status": "DONE"}
            self._state = state
            self._finish(store, datetime.now(IST), status="ERROR",
                         reason="state unreadable or inconsistent with journal; no entry today")
            return self._state
        else:
            state = {"day": day.isoformat(), "status": "WAITING"}
        self._state = state
        return state

    def _from_journal(self, row, day):
        direction = 1 if row.get("direction") == "LONG" else -1
        return {"day": day.isoformat(), "status": "OPEN", "direction": direction,
                "stop": _f(row["stop"]), "target": _f(row["target"]),
                "entry": _f(row["entry_index"]), "risk": _f(row["risk_points"]),
                "gap": (_f(row["gap_pct"]) or 0.0) / 100,
                "last_bar": datetime.combine(day, DECISION_BAR, IST).isoformat(),
                "strike": _f(row["strike"]), "option_type": row.get("option_type", ""),
                "lot": int(_f(row["lot_size"]) or 0), "expiry": row.get("expiry", ""),
                "key": row.get("instrument_key", ""), "entry_ltp": _f(row["entry_ltp"]),
                "entry_bid": _f(row["entry_bid"]), "entry_ask": _f(row["entry_ask"]),
                "entry_fill": _f(row["entry_fill"]), "entry_time": row.get("entry_time", ""),
                "missing_bars": 0,
                "ref_official": _f(row.get("ref_official_close")),
                "ref_last_trade": _f(row.get("ref_last_trade_close"))}

    def _save(self, store):
        """Atomic replace with retries. The state file is only a cache — the
        journal is the source of truth — so a persistent failure (e.g. a OneDrive
        lock) is logged and tracking CONTINUES from memory; a restart would
        reconcile from the journal (audit 2026-10-10 #2)."""
        path = store.root / self.state_name
        temporary = path.with_suffix(".tmp")
        last = None
        for delay in (0.0, *SAVE_RETRY_SECONDS):
            time.sleep(delay)
            try:
                store.root.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(self._state), encoding="utf-8")
                os.replace(temporary, path)
                return True
            except OSError as error:
                last = error
        LOGGER.error("Could not save S3 state cache (%s); continuing from memory, "
                     "journal remains authoritative", type(last).__name__)
        return False

    def _finish(self, store, now, **values):
        """Write the day's final row. If the journal write fails, the row is kept
        pending and retried next cycle — never silently lost (audit #4)."""
        self._state["status"] = "DONE"
        if not self._record(store, now, **values):
            self._state["status"] = "PENDING_WRITE"
            self._state["pending"] = {"now": now.isoformat(),
                                      "values": {k: v for k, v in values.items()}}
            LOGGER.error("S3 %s row NOT written; will retry next cycle", values.get("status"))

    def _record(self, store, now, **values):
        row = {key: "" for key in HEADER}
        row.update(recorded_at=now.isoformat(), day=self._state["day"],
                   rules_version=self.rules, protocol_version=EXECUTION_PROTOCOL,
                   ref_official_close=self._state.get("ref_official", ""),
                   ref_last_trade_close=self._state.get("ref_last_trade", ""), **values)
        ok = store.append_one(self.file, tuple(row[key] for key in HEADER))
        if ok:
            LOGGER.info("%s forward %s: %s", self.variant, values.get("status"),
                        values.get("reason", ""))
        else:
            LOGGER.error("%s forward %s row FAILED to write", self.variant, values.get("status"))
        if ok and self.notify is not None and row["status"] in EMAIL_STATUSES:
            try:
                self.notify(*email_for({k: ("" if v is None else v) for k, v in row.items()}))
            except Exception:
                LOGGER.exception("S3 email failed; the journal row is recorded")
        return ok

    def _chain(self, inputs, now):
        chain = inputs.option_chain
        if chain is None:
            return None
        age = (now - chain.fetched_at).total_seconds()
        return chain if 0 <= age <= self.settings.feed.option_chain_stale_seconds else None

    # ----------------------------------------------------------------- cycle

    def on_cycle(self, inputs, store, lot_size, now=None, expiries=(), reference_verified=True):
        """Advance the forward test by one analysis cycle. Never raises.

        `reference_verified` is the runner's statement that the 09:15–09:25 bars
        are complete (REST-confirmed or fully observed live). False makes the
        decision NO_DATA rather than act on a bar rebuilt from partial ticks.
        """
        if not self.enabled:
            return
        try:
            self._step(inputs, store, lot_size, require_aware(now or inputs.now), tuple(expiries),
                       reference_verified)
        except Exception:
            LOGGER.exception("S3 forward tracker failed this cycle; production unaffected")

    def _step(self, inputs, store, lot_size, now, expiries, reference_verified=True):
        day = now.date()
        state = self._load(store, day)
        if state["status"] == "PENDING_WRITE":
            pending = state.pop("pending")
            self._finish(store, datetime.fromisoformat(pending["now"]), **pending["values"])
            self._save(store)
            return
        if state["status"] == "DONE":
            return
        today = session_bars(inputs.closed_candles, day)
        if state["status"] == "WAITING":
            self._try_entry(inputs, store, lot_size, now, today, expiries, reference_verified)
        if state["status"] == "OPEN":
            self._try_exit(inputs, store, now, today)
        self._save(store)

    def on_shutdown(self, store, now):
        """Session stopping with a position open: record it, never leave it dangling
        (audit #9). The exit is UNOBSERVED; no price is invented."""
        if not self.enabled:
            return
        try:
            state = self._load(store, now.date())
            if state["status"] != "OPEN":
                return
            self._finish(store, now, status="UNPRICED", reason="SESSION_STOPPED_BEFORE_EXIT",
                         direction="LONG" if state["direction"] > 0 else "SHORT",
                         gap_pct=round(state["gap"] * 100, 3), entry_time=state["entry_time"],
                         entry_index=state["entry"], stop=round(state["stop"], 2),
                         target=state["target"], risk_points=round(state["risk"], 2),
                         expiry=state["expiry"], strike=state["strike"],
                         option_type=state["option_type"], instrument_key=state["key"],
                         entry_fill=state["entry_fill"], exit_time=now.isoformat(),
                         exit_reason="SESSION_STOPPED_BEFORE_EXIT", exit_quality="UNOBSERVED",
                         missing_bars=state.get("missing_bars", 0))
            self._save(store)
        except Exception:
            LOGGER.exception("%s shutdown record failed", self.variant)

    def _try_entry(self, inputs, store, lot_size, now, today, expiries, reference_verified=True):
        state = self._state
        decided_at = datetime.combine(now.date(), DECISION_AT, IST)
        if now < decided_at:
            return
        lag = now - decided_at
        if lag > FILL_WINDOW:
            self._finish(store, now, status="MISSED",
                         reason=f"first evaluation {lag.total_seconds():.0f}s after 09:30; "
                                f"fill window is {FILL_WINDOW.total_seconds():.0f}s",
                         fill_lag_seconds=round(lag.total_seconds(), 1))
            return
        if not reference_verified:
            self._finish(store, now, status="NO_DATA",
                         reason="opening bars not verified complete (session started mid-bar "
                                "or feed gap, and REST confirmation unavailable)")
            return
        # Both references are recorded every day, whichever this variant uses.
        state["ref_official"] = previous_close(inputs.closed_candles, now.date(), PREVIOUS_CLOSE_BAR)
        state["ref_last_trade"] = previous_close(inputs.closed_candles, now.date(), LAST_CONTINUOUS_BAR)
        problem = reference_problem(inputs.closed_candles, now.date(), self.reference)
        if problem:
            self._finish(store, now, status="NO_DATA", reason=problem)
            return
        decision_bar = next(b for b in today if _clock(b) == DECISION_BAR)
        signal, reason = decide(today, previous_close(inputs.closed_candles, now.date(), self.reference),
                                wilder_atr(inputs.closed_candles, decision_bar.start))
        if signal is None:
            self._finish(store, now, status="NO_SIGNAL", reason=reason)
            return

        option_type = "CE" if signal["direction"] > 0 else "PE"
        strike = round(signal["entry"] / STRIKE_STEP) * STRIKE_STEP
        expected = nearest_expiry_from_tomorrow(expiries, now.date())
        chain = self._chain(inputs, now)
        leg, unavailable = None, ""
        if expected is None:
            unavailable = "no listed expiry >= tomorrow"
        elif chain is None:
            unavailable = "no fresh option chain"
        elif chain.fetched_at < decided_at:
            # A chain read before 09:30:00 holds pre-decision quotes (audit #5).
            unavailable = f"option chain fetched {chain.fetched_at:%H:%M:%S}, before the 09:30 decision"
        elif chain.expiry != expected:
            unavailable = f"chain expiry {chain.expiry} is not the nearest >= tomorrow ({expected})"
        else:
            row = chain.strike_at(float(strike))
            leg = None if row is None else (row.call if option_type == "CE" else row.put)
            if leg is None or not leg.ask_price or leg.ask_price <= 0:
                unavailable, leg = "no live ask for the ATM option", None
        priced = leg is not None
        values = dict(direction="LONG" if signal["direction"] > 0 else "SHORT",
                      gap_pct=round(signal["gap"] * 100, 3), entry_time=now.isoformat(),
                      entry_index=signal["entry"], stop=round(signal["stop"], 2),
                      target=signal["target"], risk_points=round(signal["risk"], 2),
                      expiry=expected or "", strike=strike, option_type=option_type,
                      instrument_key=leg.instrument_key if leg else "",
                      lot_size=lot_size if priced else "",
                      entry_ltp=leg.last_price if leg else None,
                      entry_bid=leg.bid_price if leg else None,
                      entry_ask=leg.ask_price if leg else None,
                      entry_fill=leg.ask_price if leg else None,
                      fill_lag_seconds=round(lag.total_seconds(), 1))
        # Journal first: if the OPEN row cannot be written, do not open at all —
        # and say so in a final row (retried until written).
        if not self._record(store, now, status="OPEN" if priced else "OPEN_UNPRICED",
                            reason="signal" if priced else
                            f"{unavailable}; index path still tracked", **values):
            self._finish(store, now, status="ERROR",
                         reason="entry row could not be written; no position taken")
            return
        refs = {"ref_official_close": state.get("ref_official"),
                "ref_last_trade_close": state.get("ref_last_trade")}
        state.update(self._from_journal({**{k: "" for k in HEADER},
                                         **{k: ("" if v is None else v)
                                            for k, v in {**values, **refs}.items()}},
                                        now.date()))
        state["last_bar"] = signal["bar"].isoformat()

    def _try_exit(self, inputs, store, now, today):
        state = self._state
        last = datetime.fromisoformat(state["last_bar"])
        exit_hit, exit_bar = None, None
        for bar in (b for b in today if b.start > last):
            gap = int((bar.start - last).total_seconds() // 300) - 1
            if gap > 0:
                state["missing_bars"] = state.get("missing_bars", 0) + gap
            last = bar.start
            state["last_bar"] = bar.start.isoformat()
            exit_hit = check_exit(state["direction"], state["stop"], state["target"], bar)
            if exit_hit:
                exit_bar = bar
                break
        if exit_hit is None:
            if now.timetz().replace(tzinfo=None) < dtime(15, 20):
                return
            exit_hit = ("SESSION_END_NO_EXIT_BAR", inputs.spot)
        reason, level = exit_hit

        leg = None
        chain = self._chain(inputs, now)
        if chain is not None and state.get("key"):
            for item in chain.strikes:
                for candidate in (item.call, item.put):
                    if candidate is not None and candidate.instrument_key == state["key"]:
                        leg = candidate
        if exit_bar is None:
            delay, quality = None, "UNOBSERVED"
        else:
            delay = round((now - (exit_bar.start + timedelta(minutes=5))).total_seconds() / 60, 1)
            timely = (delay <= TIMELY_MINUTES and not state.get("missing_bars")
                      and not state.get("recovered"))
            quality = "TIMELY" if timely else "DELAYED"
        fill = leg.bid_price if leg and leg.bid_price and leg.bid_price > 0 else None
        gross = cost = net = None
        status = "CLOSED"
        if state.get("entry_fill") and fill:
            units = int(state["lot"])
            gross = (fill - state["entry_fill"]) * units
            cost = charges.round_trip_charges(state["entry_fill"], fill, units, self.settings)
            net = gross - cost
        else:
            status = "UNPRICED"
        self._finish(store, now, status=status, reason=reason,
                     direction="LONG" if state["direction"] > 0 else "SHORT",
                     gap_pct=round(state["gap"] * 100, 3), entry_time=state["entry_time"],
                     entry_index=state["entry"], stop=round(state["stop"], 2),
                     target=state["target"], risk_points=round(state["risk"], 2),
                     expiry=state["expiry"], strike=state["strike"],
                     option_type=state["option_type"], instrument_key=state["key"],
                     lot_size=state["lot"] or "", entry_ltp=state["entry_ltp"],
                     entry_bid=state["entry_bid"], entry_ask=state["entry_ask"],
                     entry_fill=state["entry_fill"], exit_time=now.isoformat(),
                     exit_reason=reason, exit_index=round(level, 2),
                     exit_ltp=leg.last_price if leg else None,
                     exit_bid=leg.bid_price if leg else None,
                     exit_ask=leg.ask_price if leg else None, exit_fill=fill,
                     pricing_delay_min=delay, exit_quality=quality,
                     missing_bars=state.get("missing_bars", 0),
                     gross=None if gross is None else round(gross, 2),
                     charges=None if cost is None else round(cost, 2),
                     net=None if net is None else round(net, 2))


def forward_summary(data_root) -> str:
    """Running tallies for S3 and the paired S3-LTP. Only TIMELY priced exits pool."""
    return "\n\n".join(_variant_summary(data_root, name) for name in VARIANTS)


def _variant_summary(data_root, variant) -> str:
    config = VARIANTS[variant]
    finals = []
    for path in sorted(data_root.glob("*/" + config["file"])):
        with open(path, encoding="utf-8") as handle:
            rows = [r for r in csv.DictReader(handle) if r.get("status") not in OPEN_STATUSES]
        if rows:
            finals.append(rows[-1])
    title = "S3 FORWARD TEST" if variant == "S3" else "S3-LTP PAIRED FORWARD TEST (research, silent)"
    if not finals:
        return f"{title} (paper): no sessions recorded yet."
    counts = {}
    for row in finals:
        key = row["status"] + (f"/{row['exit_quality']}" if row.get("exit_quality") else "")
        counts[key] = counts.get(key, 0) + 1
    timely = [float(r["net"]) for r in finals
              if r["status"] == "CLOSED" and r.get("exit_quality") == "TIMELY" and r.get("net")]
    other = [float(r["net"]) for r in finals
             if r["status"] == "CLOSED" and r.get("exit_quality") != "TIMELY" and r.get("net")]
    last = finals[-1]
    lines = [f"{title} (paper; rules {config['rules']}; protocol {EXECUTION_PROTOCOL})",
             f"Sessions: {len(finals)}  {counts}",
             (f"Timely priced trades: {len(timely)}  wins {sum(n > 0 for n in timely)}  "
              f"net Rs {sum(timely):+,.0f}") if timely else "Timely priced trades: 0"]
    if other:
        lines.append(f"Delayed/unobserved exits (not pooled): {len(other)}, net Rs {sum(other):+,.0f}")
    lines += [f"Latest {last['day']}: {last['status']} - {last.get('reason', '')}"
              + (f", net Rs {float(last['net']):+,.0f}" if last.get("net") else ""),
              "Evidence threshold: at least 30 weeks of forward data before any conclusion."]
    return "\n".join(lines)
