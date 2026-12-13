"""Phase 3: replay the production strategy over real expired-option history.

The SAME `AnalysisEngine.run_cycle()` that runs live is fed, one closed
5-minute candle at a time, with:

* NIFTY 5-minute candles (prior sessions included for indicator warm-up),
* an option chain rebuilt from the REAL traded 5-minute candles of the
  expired NIFTY contracts: last price, open interest, previous-day OI, volume,
* India VIX at the same instant, and its one-year percentile (IV rank).

Assumptions, because the historical data does not contain them. Every result
produced here is subject to these and they are printed with every report:

1. Bid/ask: not in the history. A spread of max(0.10, 0.5% of premium) is
   modelled around the traded price, so every entry pays the ask and every exit
   receives the bid, as live.
2. IV and greeks: computed from the real traded premium with Black-Scholes
   (r = 6.5%, no dividend), not supplied by the broker.
3. Stops: checked at 5-minute closes only; live checks between candles too.
4. AI review: absent. Historical AI verdicts do not exist, so this measures
   the deterministic engine alone.
5. A contract that did not trade in a bar keeps its last traded price (never
   a later one). Contracts that never traded that day are absent.

No look-ahead: a cycle closing at T sees candles that closed at or before T.

    python -m research.backtest --start 2024-10-01 --end 2026-10-06 \
        --label baseline [--set KEY=VALUE ...] [--workers 6]
"""

import argparse
import csv
import io
import json
import logging
import math
import os
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.download_history import HISTORY_DIR, in_session  # noqa: E402
from research.manifest import (  # noqa: E402
    QUOTE_MAX_AGE_MINUTES, fingerprint, oos_allowed, write_manifest,
)

STAGE = "engine_backtest"
IS_END = "2026-01-31"
ENGINE_RULE = "IS n>=80, mean budgetR>0, iid bootstrap CI low>-0.05 (Phase 4 rule)"

R = 0.065
EXPIRY_CLOSE = dtime(15, 30)


# ------------------------------------------------------------- Black-Scholes

def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def bs_price(call, spot, strike, years, vol):
    if years <= 0 or vol <= 0:
        return max(0.0, spot - strike) if call else max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + (R + 0.5 * vol * vol) * years) / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    if call:
        return spot * _norm_cdf(d1) - strike * math.exp(-R * years) * _norm_cdf(d2)
    return strike * math.exp(-R * years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def greeks(call, price, spot, strike, years):
    """(iv %, delta, gamma, theta per day, vega per 1 vol point) or Nones."""
    if price is None or price <= 0 or years <= 0:
        return None, None, None, None, None
    intrinsic = max(0.0, spot - strike) if call else max(0.0, strike - spot)
    if price <= intrinsic + 0.01:
        return None, None, None, None, None
    low, high = 0.005, 3.0
    for _ in range(60):
        mid = (low + high) / 2
        if bs_price(call, spot, strike, years, mid) > price:
            high = mid
        else:
            low = mid
    vol = (low + high) / 2
    if vol >= 2.99:
        return None, None, None, None, None
    root = math.sqrt(years)
    d1 = (math.log(spot / strike) + (R + 0.5 * vol * vol) * years) / (vol * root)
    d2 = d1 - vol * root
    delta = _norm_cdf(d1) if call else _norm_cdf(d1) - 1
    gamma = _norm_pdf(d1) / (spot * vol * root)
    decay = -spot * _norm_pdf(d1) * vol / (2 * root)
    carry = R * strike * math.exp(-R * years) * (_norm_cdf(d2) if call else -_norm_cdf(-d2))
    theta = (decay - carry) / 365
    vega = spot * _norm_pdf(d1) * root / 100
    return vol * 100, delta, gamma, theta, vega


# -------------------------------------------------------------------- data

def _read(path):
    with open(path, encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def index_bars(name):
    """date -> list of (start datetime, o, h, l, c)."""
    from app.utils.time_utils import parse_iso
    by_day = defaultdict(list)
    for path in sorted((HISTORY_DIR / "index").glob(f"{name}_5m_*.csv")):
        for row in _read(path):
            if not in_session(row["timestamp"]):
                continue
            start = parse_iso(row["timestamp"])
            by_day[start.date()].append((start, float(row["open"]), float(row["high"]),
                                         float(row["low"]), float(row["close"])))
    return {day: sorted(bars) for day, bars in by_day.items()}


def option_book(expiry):
    """(type, strike) -> {bar start: (close, volume, oi)}, plus contract metadata."""
    from app.utils.time_utils import parse_iso
    folder = HISTORY_DIR / "options" / expiry
    contracts = {}
    for item in json.loads((folder / "contracts.json").read_text(encoding="utf-8")):
        contracts[(item.get("instrument_type"), float(item.get("strike_price", 0)))] = item
    book = {}
    for path in folder.glob("*_*.csv"):
        kind, strike = path.stem.split("_")
        series = {}
        for row in _read(path):
            try:
                series[parse_iso(row["timestamp"])] = (
                    float(row["close"]), int(float(row["volume"] or 0)),
                    float(row["oi"]) if row["oi"] not in ("", None) else None)
            except ValueError:
                continue
        book[(kind, float(strike))] = series
    return book, contracts


def record_prints(book, start, last_seen, day_volume):
    """Register the option bars starting at `start`. Volume always counts; only a TRADED bar
    (volume > 0) is a fresh price. An untraded bar carries an old close and must not reset the
    quote's age under the freshness rule (owner decision, 11 Nov 2026; overnight audit)."""
    for key, series in book.items():
        bar = series.get(start)
        if bar is not None:
            day_volume[key] += bar[1]
            if bar[1] > 0:
                last_seen[key] = (start, bar)


# --------------------------------------------------------------- one day

def run_day(task):
    """Replay one session. Returns (trades, cycle_stats)."""
    # `settings` is the frozen instance recorded in the run's manifest; it is
    # never reloaded per day, so every session replays the same configuration.
    (day, expiry, settings, label) = task
    logging.disable(logging.CRITICAL)
    _apply_research_overrides()
    from app.alerts.console import ConsoleNotifier
    from app.alerts.manager import AlertManager, AlertState
    from app.analysis import ai_analyzer
    from app.engine.analysis_engine import AnalysisEngine, CycleInputs
    from app.market_data.data_health import HealthMonitor
    from app.market_data.models import (
        Candle, FeedState, OptionChainSnapshot, OptionLeg, OptionStrike, OptionType,
    )
    from app.options import premium_checks
    from app.risk.risk_engine import DayState, RiskEngine
    from app.utils.time_utils import IST

    nifty, vix = _cache("NIFTY"), _cache("VIX")
    book, contracts = _book_cache(expiry)
    expiry_at = datetime.combine(date.fromisoformat(expiry), EXPIRY_CLOSE, IST)

    days = sorted(nifty)
    position = days.index(day)
    warm = [d for d in days[max(0, position - 3):position]]
    history = [Candle("NSE_INDEX|Nifty 50", b[0], 5, b[1], b[2], b[3], b[4], closed=True)
               for d in warm + [day] for b in nifty[d]]
    today_start = next(i for i, c in enumerate(history) if c.start.date() == day)

    previous_day = days[position - 1] if position else None
    vix_days = sorted(d for d in vix if d < day)
    vix_closes = [vix[d][-1][4] for d in vix_days[-252:]]
    vix_prev = vix_closes[-1] if vix_closes else None
    vix_today = {b[0]: b[4] for b in vix.get(day, [])}

    # Previous-session OI per contract: the last bar before today.
    prev_oi = {}
    for key, series in book.items():
        earlier = [stamp for stamp in series if stamp.date() < day]
        if earlier:
            prev_oi[key] = series[max(earlier)][2]

    lot = next((int(float(c.get("lot_size") or 0)) for c in contracts.values()
                if c.get("lot_size")), settings.risk.lot_size)
    risk = RiskEngine(settings, DayState(day=day))
    risk.lot_size_override = lot
    timing = os.environ.get(_ENV_PREFIX + "ENTRY_TIMING")
    gate = None
    if timing:
        gate = TimingGate(timing, history, risk.evaluate, today_start)
        risk.evaluate = gate
    alerts = AlertManager(settings, [ConsoleNotifier(io.StringIO())], AlertState())
    engine = AnalysisEngine(settings, risk, alerts, journal=None,
                            analyzer=ai_analyzer.DisabledAnalyzer())
    monitor = HealthMonitor(settings)
    step = settings.instruments.strike_step
    each_side = settings.instruments.atm_strikes_each_side

    last_seen = {}
    day_volume = defaultdict(int)
    trades, stats = [], defaultdict(int)
    gap = None
    if previous_day is not None:
        gap = (nifty[day][0][1] / nifty[previous_day][-1][4] - 1) * 100

    for index in range(today_start, len(history)):
        candle = history[index]
        closed_at = candle.start + timedelta(minutes=5)
        # Real option prints that closed at or before this instant.
        record_prints(book, candle.start, last_seen, day_volume)
        spot = candle.close
        atm = math.floor(spot / step + 0.5) * step
        wanted = {atm + k * step for k in range(-each_side, each_side + 1)}
        if engine.position is not None and engine.position.is_open:
            wanted.add(engine.position.contract.strike)
        years = max((expiry_at - closed_at).total_seconds(), 60) / (365 * 24 * 3600)
        strikes = []
        for strike in sorted(wanted):
            legs = {}
            for kind, option_type in (("CE", OptionType.CE), ("PE", OptionType.PE)):
                seen = last_seen.get((kind, strike))
                meta = contracts.get((kind, strike))
                # A print older than the freshness limit is not a quote: the leg
                # is absent from the chain rather than re-dated as current.
                if (seen is None or meta is None or
                        candle.start - seen[0] > timedelta(minutes=QUOTE_MAX_AGE_MINUTES)):
                    legs[kind] = None
                    continue
                price, _, oi = seen[1]
                half = max(0.05, price * 0.0025)
                iv, delta, gamma, theta, vega = greeks(kind == "CE", price, spot, strike, years)
                legs[kind] = OptionLeg(
                    instrument_key=meta["instrument_key"], option_type=option_type,
                    last_price=price, open_interest=oi,
                    previous_open_interest=prev_oi.get((kind, strike)),
                    volume=day_volume[(kind, strike)],
                    bid_price=round(max(price - half, 0.05), 2),
                    ask_price=round(price + half, 2),
                    implied_volatility=iv, delta=delta, gamma=gamma, theta=theta, vega=vega)
            if legs["CE"] or legs["PE"]:
                strikes.append(OptionStrike(strike=strike, expiry=expiry,
                                            call=legs["CE"], put=legs["PE"]))
        chain = OptionChainSnapshot(underlying_key="NSE_INDEX|Nifty 50", expiry=expiry,
                                    fetched_at=closed_at, spot=spot, strikes=tuple(strikes))

        vix_now = vix_today.get(candle.start)
        percentile, history_days = premium_checks.vix_percentile(vix_now, vix_closes)
        health = monitor.report(
            feed_state=FeedState.CONNECTED, underlying_updated_at=closed_at,
            option_chain_updated_at=closed_at,
            vix_updated_at=closed_at if vix_now is not None else None,
            last_closed_candle=candle, indicators_ready=index >= settings.strategy.warmup_candles_needed(),
            market_open=settings.risk.market_open_time <= closed_at.time() < settings.risk.market_close_time,
            reference=closed_at)
        inputs = CycleInputs(
            closed_candles=history[:index + 1], spot=spot, option_chain=chain, health=health,
            vix=vix_now,
            vix_change=(vix_now - vix_prev) if vix_now is not None and vix_prev else None,
            vix_change_percent=((vix_now / vix_prev - 1) * 100) if vix_now is not None and vix_prev else None,
            vix_percentile=percentile, vix_history_days=history_days,
            expiry=expiry, now=closed_at)
        open_before = engine.position is not None and engine.position.is_open
        if gate is not None:
            gate.index = index
        result = engine.run_cycle(inputs)
        stats[str(result.decision)] += 1
        if result.signal.candidate.value != "NO_TRADE":
            stats["candidates"] += 1
        if not open_before and engine.position is not None and engine.position.is_open:
            engine.position._features = _features(result, gap, percentile, day, expiry)

    if engine.position is not None and engine.position.is_open and engine.last_snapshot is not None:
        engine.force_close(engine.last_snapshot)

    for item in engine.closed_positions + ([engine.position] if engine.position else []):
        if item is None or item.is_open:
            continue
        held = (item.closed_at - item.opened_at).total_seconds() / 60 if item.closed_at else None
        features = getattr(item, "_features", {})
        trades.append(dict(
            label=label, day=day.isoformat(), expiry=expiry,
            opened=item.opened_at.strftime("%H:%M"), direction=str(item.direction),
            strike=item.contract.strike, lots=item.lots, lot_size=lot,
            entry_premium=item.entry_premium, exit_premium=item.exit_premium,
            exit_reason=str(item.exit_reason), held_minutes=round(held or 0, 1),
            gross=round(item.gross_pnl, 2), charges=round(item.charges, 2),
            net=round(item.total_pnl, 2),
            net_per_lot=round(item.total_pnl / max(item.lots, 1), 2),
            premium_points=round((item.exit_premium or item.entry_premium) - item.entry_premium, 2),
            **features))
    return trades, dict(stats)


def _features(result, gap, percentile, day, expiry):
    snapshot, signal = result.snapshot, result.signal
    return dict(
        regime=str(snapshot.regime), confidence=str(signal.confidence),
        bull=signal.bullish_score, bear=signal.bearish_score,
        vix=snapshot.volatility.vix, vix_rank=None if percentile is None else round(percentile, 1),
        gap_pct=None if gap is None else round(gap, 3),
        dte=(date.fromisoformat(expiry) - day).days,
        weekday=day.strftime("%a"))


_CACHES = {}


def _cache(name):
    if name not in _CACHES:
        _CACHES[name] = index_bars(name)
    return _CACHES[name]


def _book_cache(expiry):
    key = ("book", expiry)
    if key not in _CACHES:
        _CACHES.clear() if len(_CACHES) > 6 else None
        _CACHES[key] = option_book(expiry)
    return _CACHES[key]


# Engine constants that are not settings. A backtest may override them for a
# registered variant; they reach worker processes through the environment and
# are part of the run's fingerprint (they stay in `overrides`). Production code
# is never modified.
# `room_filter=off` disables the room check for normal and breakout setups alike
# (settings validation keeps breakout clearance within 0.5-0.8 ATR, so it cannot
# be zeroed through a setting).
RESEARCH_CONSTANTS = {"min_room_atr": ("app.analysis.signal_engine", "_MIN_ROOM_ATR"),
                      "room_filter": ("app.analysis.signal_engine", "_room_check"),
                      # 9 Nov 2026: entry-timing variants (TimingGate), not a module constant.
                      "entry_timing": (None, None)}
_ENV_PREFIX = "NIFTY_RESEARCH_"
_TIMING_VARIANTS = ("t1", "t2", "t3")


class TimingGate:
    """Entry-timing variants pre-registered 9 Nov 2026 (docs/STRATEGY_LAB.md, before
    any result), applied as an extra veto on the risk engine's final verdict. The
    engine still decides every entry, contract, stop, target and size; a variant only
    refuses or defers. A deferred entry happens only if the engine again proposes the
    same direction on a later bar that meets the condition (its plan is the engine's
    own plan at that bar). Uses closed bars only.

      t1  deferred pullback: on a signal, wait up to 3 bars for a retrace of at least
          0.5 ATR against the signal without breaching the plan's stop; enter then.
      t2  skip extended: refuse when the 30-minute move in the trade direction is at
          least 1.0 ATR.
      t3  breakout acceptance: a signal on the bar that broke the session extreme is
          not taken; it is taken on the NEXT bar only if that bar closed beyond the
          broken level. Non-breakout signals are unchanged.
    """

    def __init__(self, variant: str, history, evaluate, today_start: int):
        self.variant, self.history, self.evaluate = variant, history, evaluate
        self.today_start = today_start
        self.index = None               # set by run_day before each cycle
        self.pending = None

    def atr(self, i: int, n: int = 14) -> float | None:
        trs = []
        for j in range(max(1, i - n + 1), i + 1):
            c, p = self.history[j], self.history[j - 1]
            trs.append(max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)))
        return sum(trs) / len(trs) if trs else None

    def __call__(self, timestamp, candidate, contract, plan, market_blocks):
        decision = self.evaluate(timestamp, candidate, contract, plan, market_blocks)
        if not decision.approved or plan is None or self.index is None:
            return decision
        reason = self.veto(candidate, plan)
        if reason is None:
            return decision
        return replace(decision, approved=False, reasons=tuple(decision.reasons) + (reason,))

    def veto(self, candidate, plan) -> str | None:
        from app.market_data.models import Candidate
        i, bars = self.index, self.history
        sign = 1 if candidate is Candidate.CALL_CANDIDATE else -1
        a = self.atr(i)
        if not a or i < 6:
            return None
        close = bars[i].close
        if self.variant == "t2":
            if i - 6 < self.today_start:
                return None             # no same-session bar 30 min back (never the overnight gap)
            moved = sign * (close - bars[i - 6].close) / a
            return f"T2_EXTENDED {moved:.2f} ATR in 30 min" if moved >= 1.0 else None
        if self.variant == "t1":
            p = self.pending
            if p is not None and p["sign"] == sign and i - p["at"] <= 3:
                window = bars[p["at"] + 1:i + 1]
                if sign > 0:
                    retraced = p["close"] - min(b.low for b in window) >= 0.5 * p["atr"]
                    breached = min(b.low for b in window) <= p["stop"]
                else:
                    retraced = max(b.high for b in window) - p["close"] >= 0.5 * p["atr"]
                    breached = max(b.high for b in window) >= p["stop"]
                if breached:
                    self.pending = None
                    return "T1_STOP_BREACHED_WHILE_WAITING"
                if retraced:
                    self.pending = None
                    return None
                return "T1_WAITING_FOR_PULLBACK"
            self.pending = {"sign": sign, "at": i, "close": close, "atr": a, "stop": plan.stop}
            return "T1_DEFERRED"
        if self.variant == "t3":
            p = self.pending
            if p is not None and p["sign"] == sign and i == p["at"] + 1:
                self.pending = None
                accepted = close > p["level"] if sign > 0 else close < p["level"]
                return None if accepted else "T3_NOT_ACCEPTED"
            today = bars[self.today_start:i]
            if not today:
                return None
            level = max(b.high for b in today) if sign > 0 else min(b.low for b in today)
            broke = bars[i].high > level if sign > 0 else bars[i].low < level
            if broke:
                self.pending = {"sign": sign, "at": i, "level": level}
                return "T3_BREAKOUT_BAR_WAIT_ACCEPTANCE"
            return None
        return None


def _no_room_check(*_args, **_kwargs):
    return None


# 3 Nov 2026 (registered before results): `room_filter=structural` keeps the room
# check but only against price-structure levels; a merged level made up only of
# round numbers and option-chain OI is not treated as overhead resistance/support.
_NON_STRUCTURAL = {"round number", "call OI addition", "put OI addition",
                   "call OI concentration", "put OI concentration"}


def _structural_room_check(original):
    def check(levels, spot, atr, candidate, *args, **kwargs):
        from app.market_data.models import LevelSet
        kept = tuple(level for level in levels.levels
                     if not set(level.source.split(" + ")) <= _NON_STRUCTURAL)
        return original(LevelSet(levels=kept), spot, atr, candidate, *args, **kwargs)
    return check


def _research_value(key, value):
    if key == "entry_timing":
        if value not in _TIMING_VARIANTS:
            raise SystemExit(f"entry_timing accepts only {', '.join(_TIMING_VARIANTS)}")
        return value
    if key == "room_filter":
        if value not in ("off", "structural"):
            raise SystemExit("room_filter accepts only 'off' or 'structural'")
        return value
    return str(float(value))


def _apply_research_overrides():
    import importlib
    for key, (module, name) in RESEARCH_CONSTANTS.items():
        value = os.environ.get(_ENV_PREFIX + key.upper())
        if value is None or module is None:
            continue
        target = importlib.import_module(module)
        if key == "room_filter":
            setattr(target, name, _no_room_check if value == "off"
                    else _structural_room_check(getattr(target, name)))
        else:
            setattr(target, name, float(value))


def _settings(base, overrides):
    """Production settings, AI off, paper capital fixed, plus explicit overrides."""
    from app.config.settings import AIConfig
    settings = replace(base, ai=AIConfig(enabled=False, required=False, provider="none"),
                       alerts=replace(base.alerts, channels=("console",), require_remote=False))
    risk, strategy, instruments = {}, {}, {}
    for key, value in (overrides or {}).items():
        if key in RESEARCH_CONSTANTS:
            continue
        for target, section in ((risk, base.risk), (strategy, base.strategy),
                                (instruments, base.instruments)):
            if hasattr(section, key):
                current = getattr(section, key)
                if isinstance(current, bool):
                    target[key] = str(value).lower() in ("1", "true", "yes")
                elif isinstance(current, dtime):
                    target[key] = dtime.fromisoformat(value)
                else:
                    target[key] = type(current)(value)
                break
        else:
            raise SystemExit(f"Unknown setting: {key}")
    return replace(settings, risk=replace(settings.risk, **risk),
                   strategy=replace(settings.strategy, **strategy),
                   instruments=replace(settings.instruments, **instruments))


def plan_days(start, end, min_days_to_expiry):
    expiries = json.loads((HISTORY_DIR / "options" / "expiries.json").read_text(encoding="utf-8"))
    ready = sorted(e for e in expiries if (HISTORY_DIR / "options" / e / ".complete").exists())
    nifty = _cache("NIFTY")
    tasks = []
    for day in sorted(nifty):
        if not start <= day <= end:
            continue
        floor = day + timedelta(days=min_days_to_expiry)
        expiry = next((e for e in sorted(expiries) if date.fromisoformat(e) >= floor), None)
        if expiry is None or expiry not in ready:
            continue
        # The contract window must reach back to this day.
        tasks.append((day, expiry))
    return tasks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2024-10-01")
    parser.add_argument("--end", default=IS_END,
                        help="in-sample end by default; later dates need --oos")
    parser.add_argument("--oos", action="store_true",
                        help="simulate ONLY the OOS window; requires a recorded IS PASS for --label")
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--set", action="append", default=[], help="SETTING=VALUE (field name)")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    args = parser.parse_args()
    overrides = dict(item.split("=", 1) for item in args.set)
    for key in RESEARCH_CONSTANTS:
        if key in overrides:
            os.environ[_ENV_PREFIX + key.upper()] = _research_value(key, overrides[key])
        else:
            os.environ.pop(_ENV_PREFIX + key.upper(), None)
    from app.config.settings import load_settings
    base = _settings(load_settings(), overrides)
    assumptions = "0.5% modelled spread, Black-Scholes IV/greeks, 5m stops, no AI"
    run_print = fingerprint(STAGE, args.label, base, [args.start, IS_END], ENGINE_RULE,
                            {"overrides": overrides, "assumptions": assumptions})
    if args.oos:
        if not oos_allowed(STAGE, args.label, run_print):
            print(f"Refused: {args.label} has no IS PASS recorded for this exact fingerprint.")
            return 2
        start, end, args.label = date.fromisoformat(IS_END) + timedelta(days=1), date(2026, 10, 6), \
            args.label + "_oos"
    else:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        if end > date.fromisoformat(IS_END):
            print(f"Refused: --end after {IS_END} is the OOS window; use --oos after an IS PASS.")
            return 2
    folder = HISTORY_DIR / "backtests"
    run_id = write_manifest(f"backtest_{args.label}", base,
                            {"window": [start.isoformat(), end.isoformat()], "overrides": overrides,
                             "assumptions": assumptions},
                            {args.label: run_print}, [folder / f"{args.label}.csv"])
    tasks = [(day, expiry, base, args.label)
             for day, expiry in plan_days(start, end, base.instruments.min_days_to_expiry)]
    print(f"[{args.label}] {len(tasks)} sessions, {args.workers} workers, overrides={overrides}")
    trades, stats = [], defaultdict(int)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for done, (day_trades, day_stats) in enumerate(pool.map(run_day, tasks, chunksize=4), 1):
            trades += day_trades
            for key, value in day_stats.items():
                stats[key] += value
            if done % 50 == 0:
                print(f"  {done}/{len(tasks)} sessions, {len(trades)} trades")
    folder.mkdir(exist_ok=True)
    path = folder / f"{args.label}.csv"
    if trades:
        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(trades[0]))
            writer.writeheader()
            writer.writerows(trades)
    (folder / f"{args.label}.stats.json").write_text(
        json.dumps({"sessions": len(tasks), "overrides": overrides, "run_id": run_id,
                    "fingerprint": run_print, **stats}, indent=1), encoding="utf-8")
    net = sum(t["net"] for t in trades)
    wins = sum(t["net"] > 0 for t in trades)
    print(f"[{args.label}] trades={len(trades)} wins={wins} net={net:,.0f} -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
