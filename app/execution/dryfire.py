"""Dry-fire order layer: the exact real orders the system WOULD send. Nothing is sent.

For every paper ENTRY and EXIT recorded by the trading session, this builds the
order intents a live system would need:

  ENTRY  -> BUY  LIMIT at the recorded ask (rounded up to the tick)
         -> SELL SL  protective stop at the paper stop premium (broker-side stop,
                     so a crash or network loss cannot leave the position unprotected)
  EXIT   -> CANCEL the protective stop, then SELL LIMIT at the recorded bid

Each intent passes broker-style pre-trade checks against the REAL account balance
(kill switch, market hours, entry cutoff, quote freshness, spread, lot multiple,
funds, per-trade risk, daily loss, trade count, idempotency, price band) and gets
a verdict WOULD_SEND or WOULD_REJECT. Exits and stop-cancels are risk-reducing:
their checks are recorded but can never block them.

Fills are then SIMULATED from the option-chain quotes recorded after the intent
(sampled about once a minute, so this is indicative): a BUY limit fills if a later
ask is at or below it within FILL_WINDOW_SECONDS, a SELL limit if a later bid is at
or above it; a protective stop triggers when a later bid is at or below its
trigger. Slippage is measured against the paper fill.

SEND_ENABLED is a constant, not a setting. There is no code path that sends.
"""

import csv
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from app.positions.charges import BUY, SELL, order_charges
from app.utils.time_utils import require_aware

SEND_ENABLED = False
TICK = 0.05
QUOTE_MAX_AGE_SECONDS = 90
MAX_SPREAD_PERCENT = 5.0
FILL_WINDOW_SECONDS = 120
STOP_LIMIT_BUFFER = 0.05          # SL limit placed 5% below its trigger
# Marketable limits (replay of 2026-10-12: limits AT the ask/bid missed the next quotes
# as premiums moved). Entry may pay up to 1% above the ask; an exit may accept
# down to 2% below the bid. Fills still happen at the actual quoted price.
ENTRY_LIMIT_BUFFER = 0.01
EXIT_LIMIT_BUFFER = 0.02
QUOTE_LOOKBACK_SECONDS = 5        # the decision-time quote counts if this fresh
PRICE_BAND = (0.5, 1.5)           # limit must sit within 50%-150% of last traded price
KILL_SWITCH_FILE = "KILL_SWITCH"
FIELDS = ("intent_id", "created_at", "position_id", "purpose", "instrument_key", "symbol", "side",
          "order_type", "quantity", "lots", "limit_price", "trigger_price", "product", "validity",
          "verdict", "failed_checks", "checks_json", "real_affordable_lots", "funds_available",
          "est_cost", "est_charges", "est_risk", "quote_bid", "quote_ask", "quote_age_s",
          "paper_price", "sim_status", "sim_fill_price", "sim_fill_time", "slippage_vs_paper",
          "send_enabled")


def round_tick(price, up):
    """Round to the 0.05 tick. Binary floats make 70.8 / 0.05 = 1415.999..., so the
    step count is snapped first; a price already on a tick never moves."""
    import math
    steps = round(price / TICK, 6)
    steps = math.ceil(steps) if up else math.floor(steps)
    return round(steps * TICK, 2)


def _t(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except (ValueError, TypeError):
        return None


def _f(value):
    try:
        number = float(value) if value not in (None, "") else None
        return number if number is not None and math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


def _positive(value):
    number = _f(value)
    return number is not None and number > 0


def quote_checks(quote, moment):
    """Fail closed on missing, future, stale, non-finite or crossed quotes."""
    if quote is None:
        return [_check("QUOTE_FRESH", False, "no recorded quote")]
    try:
        age = (require_aware(moment) - require_aware(quote[0])).total_seconds()
    except (ValueError, TypeError, AttributeError):
        age = float("inf")
    bid, ask, ltp = quote[1:4]
    valid = all(_positive(v) for v in (bid, ask, ltp)) and bid <= ask
    spread = (ask - bid) / ((ask + bid) / 2) * 100 if valid else None
    return [
        _check("QUOTE_FRESH", 0 <= age <= QUOTE_MAX_AGE_SECONDS, f"{age:.0f}s old"),
        _check("QUOTE_VALID", valid, "positive finite bid <= ask and positive LTP required"),
        _check("SPREAD", spread is not None and spread <= MAX_SPREAD_PERCENT,
               f"{spread:.2f}%" if spread is not None else "invalid quote"),
    ]


def protection_prices(limit_price, stop_premium):
    if not (_positive(limit_price) and _positive(stop_premium)):
        return None
    trigger = round_tick(stop_premium, up=False)
    stop_limit = round_tick(trigger * (1 - STOP_LIMIT_BUFFER), up=False)
    return (trigger, stop_limit) if 0 < stop_limit <= trigger < limit_price else None


def entry_cost_and_risk(limit, stop_limit, quantity, settings):
    entry_fee = order_charges(limit, quantity, BUY, settings)
    exit_fee = order_charges(stop_limit, quantity, SELL, settings)
    return (limit * quantity + entry_fee,
            (limit - stop_limit) * quantity + entry_fee + exit_fee)


class Quotes:
    """Recorded bid/ask/ltp per option instrument from option_chain.csv."""

    def __init__(self, rows):
        self.series = {}
        for row in rows:
            stamp = _t(row.get("timestamp"))
            if stamp is None:
                continue
            for side in ("ce", "pe"):
                key = row.get(f"{side}_instrument_key")
                if key:
                    self.series.setdefault(key, []).append(
                        (stamp, _f(row.get(f"{side}_bid")), _f(row.get(f"{side}_ask")), _f(row.get(f"{side}_ltp"))))
        for values in self.series.values():
            values.sort(key=lambda q: q[0])

    def at(self, key, moment):
        latest = None
        for quote in self.series.get(key, []):
            if quote[0] <= moment:
                latest = quote
            else:
                break
        return latest

    def after(self, key, moment, seconds):
        start = moment - timedelta(seconds=QUOTE_LOOKBACK_SECONDS)
        end = moment + timedelta(seconds=seconds)
        return [q for q in self.series.get(key, []) if start <= q[0] <= end]

    def all_after(self, key, moment, until):
        return [q for q in self.series.get(key, []) if moment < q[0] <= until]


@dataclass
class Intent:
    intent_id: str
    created_at: str
    position_id: str
    purpose: str
    instrument_key: str
    symbol: str
    side: str
    order_type: str
    quantity: int
    lots: int
    limit_price: float | None
    trigger_price: float | None
    product: str = "I"                 # intraday
    validity: str = "DAY"
    verdict: str = ""
    checks: list = field(default_factory=list)
    real_affordable_lots: int | None = None
    funds_available: float | None = None
    est_cost: float | None = None
    est_charges: float | None = None
    est_risk: float | None = None
    quote_bid: float | None = None
    quote_ask: float | None = None
    quote_age_s: float | None = None
    paper_price: float | None = None
    sim_status: str = "NOT_SIMULATED"
    sim_fill_price: float | None = None
    sim_fill_time: str | None = None
    slippage_vs_paper: float | None = None

    def row(self):
        failed = [c["name"] for c in self.checks if not c["passed"]]
        data = asdict(self)
        data.pop("checks")
        return dict(data, failed_checks="|".join(failed), checks_json=json.dumps(self.checks),
                    send_enabled=SEND_ENABLED)


def intent_id(position_id, purpose):
    """Deterministic: the same paper event can never produce two different orders."""
    return hashlib.sha256(f"{position_id}|{purpose}".encode()).hexdigest()[:16]


@dataclass
class Context:
    funds_available: float | None
    risk_percent: float
    daily_loss_percent: float
    lot_size: int
    max_trades_per_day: int
    entry_cutoff: dtime
    market_open: dtime = dtime(9, 15)
    market_close: dtime = dtime(15, 30)
    kill_switch: bool = False
    trades_today: int = 0
    realised_today: float = 0.0
    seen_ids: set = field(default_factory=set)


def _check(name, passed, detail):
    return {"name": name, "passed": bool(passed), "detail": detail}


def entry_checks(intent, ctx, quote, stop_premium, settings):
    moment = _t(intent.created_at)
    checks = [
        _check("KILL_SWITCH", not ctx.kill_switch, "kill switch file absent" if not ctx.kill_switch else "KILL_SWITCH present"),
        _check("MARKET_HOURS", ctx.market_open <= moment.time() <= ctx.market_close, moment.strftime("%H:%M:%S")),
        _check("ENTRY_CUTOFF", moment.time() <= ctx.entry_cutoff, f"cutoff {ctx.entry_cutoff}"),
        _check("IDEMPOTENT", intent.intent_id not in ctx.seen_ids, intent.intent_id),
        _check("LOT_MULTIPLE", ctx.lot_size > 0 and intent.quantity > 0 and intent.quantity % ctx.lot_size == 0,
               f"{intent.quantity} units, lot {ctx.lot_size}"),
        _check("MAX_TRADES", ctx.trades_today < ctx.max_trades_per_day,
               f"{ctx.trades_today} of {ctx.max_trades_per_day} today"),
    ]
    checks.extend(quote_checks(quote, moment))
    protection = protection_prices(intent.limit_price, stop_premium)
    checks.append(_check("PROTECTIVE_STOP", protection is not None,
                         "positive protective stop and SL limit below entry required"))
    if quote is None or not all(c["passed"] for c in checks if c["name"] == "QUOTE_VALID"):
        return checks
    bid, ask, ltp = quote[1], quote[2], quote[3]
    if ltp and intent.limit_price:
        low, high = ltp * PRICE_BAND[0], ltp * PRICE_BAND[1]
        checks.append(_check("PRICE_BAND", low <= intent.limit_price <= high,
                             f"limit {intent.limit_price} vs ltp {ltp}"))
    cost = (intent.limit_price or 0) * intent.quantity
    charges = order_charges(intent.limit_price, intent.quantity, BUY, settings)
    intent.est_cost, intent.est_charges = round(cost, 2), round(charges, 2)
    funds = ctx.funds_available
    checks.append(_check("FUNDS", funds is not None and cost + charges <= funds,
                         f"need Rs {cost + charges:,.2f}, available Rs {funds:,.2f}" if funds is not None
                         else "funds unknown: fail closed"))
    if protection is not None:
        _, risk = entry_cost_and_risk(intent.limit_price, protection[1], intent.quantity, settings)
        intent.est_risk = round(risk, 2)
        budget = (funds or 0) * ctx.risk_percent / 100
        checks.append(_check("RISK_PER_TRADE", risk <= budget,
                             f"risk Rs {risk:,.2f} vs {ctx.risk_percent}% of funds = Rs {budget:,.2f}"))
    loss_budget = (funds or 0) * ctx.daily_loss_percent / 100
    checks.append(_check("DAILY_LOSS", -ctx.realised_today < loss_budget,
                         f"realised today Rs {ctx.realised_today:,.2f} vs limit Rs {loss_budget:,.2f}"))
    return checks


def affordable_lots(ctx, limit_price, stop_premium, settings=None):
    from app.config.settings import Settings
    settings = settings if settings is not None else Settings()
    protection = protection_prices(limit_price, stop_premium)
    if (not _positive(ctx.funds_available) or protection is None
            or not isinstance(ctx.lot_size, int) or ctx.lot_size <= 0
            or not _positive(ctx.risk_percent)):
        return 0
    # Charges include a fixed per-order part, so compute total order costs rather
    # than multiplying a one-lot fee. Both constraints are monotonic in quantity.
    low, high = 0, int(ctx.funds_available // (limit_price * ctx.lot_size))
    budget = ctx.funds_available * ctx.risk_percent / 100
    while low < high:
        mid = (low + high + 1) // 2
        cost, risk = entry_cost_and_risk(limit_price, protection[1], mid * ctx.lot_size, settings)
        if cost <= ctx.funds_available and risk <= budget:
            low = mid
        else:
            high = mid - 1
    return low


def simulate_buy(intent, quotes, moment):
    for stamp, _bid, ask, _ltp in quotes.after(intent.instrument_key, moment, FILL_WINDOW_SECONDS):
        if ask and ask <= intent.limit_price:
            return "FILLED", ask, stamp
    return "UNFILLED", None, None


def simulate_sell(intent, quotes, moment):
    for stamp, bid, _ask, _ltp in quotes.after(intent.instrument_key, moment, FILL_WINDOW_SECONDS):
        if bid and bid >= intent.limit_price:
            return "FILLED", bid, stamp
    return "UNFILLED", None, None


def simulate_stop(intent, quotes, start, end):
    """A broker-side SL triggers when the bid trades at/below trigger before the exit."""
    for stamp, bid, _ask, _ltp in quotes.all_after(intent.instrument_key, start, end):
        if bid is not None and bid <= intent.trigger_price:
            if bid >= intent.limit_price:
                return "TRIGGERED_FILLED", bid, stamp
            return "TRIGGERED_UNFILLED_GAP", None, stamp
    return "NOT_TRIGGERED", None, None


def build_intents(paper_rows, quotes, ctx, settings, as_of=None):
    """Process a day's paper trade rows (any order) into intents. Pure; no I/O.

    `as_of` (live mode): an event is processed only once its fill window has
    passed, so a fill is never judged before the quotes that decide it exist.
    """
    window = timedelta(seconds=FILL_WINDOW_SECONDS + 10)
    latest, opened = {}, {}
    for row in paper_rows:
        latest[row["position_id"]] = row
        if row["position_id"] not in opened:
            opened[row["position_id"]] = row
    intents = []
    for pid in sorted(opened, key=lambda p: opened[p]["opened_at"]):
        first, final = opened[pid], latest[pid]
        moment = _t(first["opened_at"])
        if as_of is not None and moment + window > as_of:
            continue
        if as_of is not None and final.get("closed_at") and _t(final["closed_at"]) + window > as_of:
            final = dict(final, status="OPEN", closed_at="")
        quote = quotes.at(first["instrument_key"], moment)
        stop_premium = _f(first.get("stop_premium"))
        ask = quote[2] if quote else None
        limit = round_tick(ask * (1 + ENTRY_LIMIT_BUFFER), up=True) if ask else _f(first["entry_premium"])
        qty, lot = int(_f(first["quantity"]) or 0), ctx.lot_size
        entry = Intent(intent_id(pid, "ENTRY"), first["opened_at"], pid, "ENTRY", first["instrument_key"],
                       first["trading_symbol"], BUY, "LIMIT", qty, qty // lot if lot else 0, limit, None,
                       funds_available=ctx.funds_available, paper_price=_f(first["entry_premium"]),
                       quote_bid=quote[1] if quote else None, quote_ask=ask,
                       quote_age_s=round((moment - quote[0]).total_seconds(), 1) if quote else None)
        entry.checks = entry_checks(entry, ctx, quote, stop_premium, settings)
        entry.real_affordable_lots = affordable_lots(ctx, limit, stop_premium, settings)
        entry.verdict = "WOULD_SEND" if all(c["passed"] for c in entry.checks) else "WOULD_REJECT"
        entry.sim_status, entry.sim_fill_price, fill_time = simulate_buy(entry, quotes, moment)
        entry.sim_fill_time = fill_time.isoformat() if fill_time else None
        if entry.sim_fill_price is not None and entry.paper_price is not None:
            entry.slippage_vs_paper = round(entry.sim_fill_price - entry.paper_price, 2)
        ctx.seen_ids.add(entry.intent_id)
        ctx.trades_today += 1
        intents.append(entry)

        stop = None
        if stop_premium:
            trigger = round_tick(stop_premium, up=False)
            stop = Intent(intent_id(pid, "PROTECTIVE_STOP"), first["opened_at"], pid, "PROTECTIVE_STOP",
                          first["instrument_key"], first["trading_symbol"], SELL, "SL", qty, entry.lots,
                          round_tick(trigger * (1 - STOP_LIMIT_BUFFER), up=False), trigger,
                          verdict="WOULD_SEND", paper_price=stop_premium)
            stop.checks = [_check("RISK_REDUCING", True, "protective orders are never blocked")]
            intents.append(stop)

        if final.get("status") == "CLOSED" and final.get("closed_at"):
            closed = _t(final["closed_at"])
            if stop is not None:
                stop.sim_status, stop.sim_fill_price, fired = simulate_stop(stop, quotes, moment, closed)
                stop.sim_fill_time = fired.isoformat() if fired else None
                # Append-only ledger: the stop row was written at entry, so its simulated
                # outcome is recorded here, on the cancel row.
                intents.append(Intent(intent_id(pid, "CANCEL_STOP"), final["closed_at"], pid, "CANCEL_STOP",
                                      first["instrument_key"], first["trading_symbol"], "CANCEL", "CANCEL",
                                      qty, entry.lots, None, stop.trigger_price, verdict="WOULD_SEND",
                                      checks=[_check("RISK_REDUCING", True, "cancel before exit")],
                                      sim_status=f"STOP_{stop.sim_status}", sim_fill_price=stop.sim_fill_price,
                                      sim_fill_time=stop.sim_fill_time, paper_price=stop_premium))
            xquote = quotes.at(first["instrument_key"], closed)
            bid = xquote[1] if xquote else None
            fresh = bool(xquote) and (closed - xquote[0]).total_seconds() <= QUOTE_MAX_AGE_SECONDS
            # Intracycle exits (stops) happen between chain snapshots; when the snapshot
            # is stale the live-tick paper exit price is the better reference.
            reference = bid if (fresh and bid) else _f(final.get("exit_premium"))
            exit_ = Intent(intent_id(pid, "EXIT"), final["closed_at"], pid, "EXIT", first["instrument_key"],
                           first["trading_symbol"], SELL, "LIMIT", qty, entry.lots,
                           round_tick(reference * (1 - EXIT_LIMIT_BUFFER), up=False) if reference else None, None,
                           verdict="WOULD_SEND", paper_price=_f(final.get("exit_premium")),
                           quote_bid=bid, quote_ask=xquote[2] if xquote else None,
                           quote_age_s=round((closed - xquote[0]).total_seconds(), 1) if xquote else None)
            exit_.checks = [_check("RISK_REDUCING", True, "exits are never blocked"),
                            _check("QUOTE_FRESH", fresh,
                                   f"{exit_.quote_age_s}s old" + ("" if fresh else "; limit priced from the live-tick paper exit")
                                   if xquote else "no quote; limit priced from the live-tick paper exit")]
            exit_.sim_status, exit_.sim_fill_price, xfill = simulate_sell(exit_, quotes, closed)
            exit_.sim_fill_time = xfill.isoformat() if xfill else None
            if exit_.sim_fill_price is not None and exit_.paper_price is not None:
                exit_.slippage_vs_paper = round(exit_.sim_fill_price - exit_.paper_price, 2)
            intents.append(exit_)
            ctx.realised_today += _f(final.get("total_pnl")) or 0.0
    return intents


def chain_delta(chain_rows, instrument_key, moment):
    """Latest recorded option delta for `instrument_key` at or before `moment`."""
    best = None
    for row in chain_rows:
        stamp = _t(row.get("timestamp"))
        if stamp is None or stamp > moment:
            continue
        for side in ("ce", "pe"):
            if row.get(f"{side}_instrument_key") == instrument_key and _f(row.get(f"{side}_delta")) is not None:
                if best is None or stamp >= best[0]:
                    best = (stamp, _f(row.get(f"{side}_delta")))
    return best[1] if best else None


def order_plan(paper_row, quote, delta, funds, settings, lot_size, *, as_of=None):
    """The complete bracket an account of `funds` would need for one paper entry.
    Pure; NOTHING IS SENT. Orders use a broker-neutral shape (instrument_key, side,
    quantity, order_type, price, trigger_price, product, validity).

    Lots = min(engine lots, lots affordable within funds AND the risk-per-trade limit).
    Target premium is an ESTIMATE: entry + |delta| x |target1 - entry spot| (first-order;
    gamma, theta and IV change are ignored), so it is labelled as such."""
    instrument = paper_row["instrument_key"]
    ask = quote[2] if quote else None
    reference = _f(ask)
    limit = round_tick(reference * (1 + ENTRY_LIMIT_BUFFER), up=True) if reference else None
    stop_premium = _f(paper_row.get("stop_premium"))
    engine_lots = max(0, int(_f(paper_row.get("lots")) or 0))
    ctx = Context(funds_available=funds, risk_percent=settings.risk.max_risk_per_trade_percent,
                  daily_loss_percent=settings.risk.max_daily_loss_percent, lot_size=lot_size,
                  max_trades_per_day=settings.risk.max_trades_per_day,
                  entry_cutoff=settings.risk.new_entry_cutoff_time)
    affordable = affordable_lots(ctx, limit, stop_premium, settings)
    lots = min(engine_lots, affordable)
    plan = {"instrument_key": instrument, "symbol": paper_row.get("trading_symbol"), "funds": funds,
            "engine_lots": engine_lots, "affordable_lots": affordable, "lots": lots, "lot_size": lot_size,
            "limit": limit, "stop_trigger": None, "stop_limit": None, "target": None,
            "target_basis": None, "orders": [], "status": "", "reason": "", "send_enabled": SEND_ENABLED,
            "scope": "PRICE_AND_SIZE_PREVIEW_ONLY_NOT_EXECUTION_APPROVAL"}
    moment = as_of if as_of is not None else _t(paper_row.get("opened_at"))
    plan["checks"] = quote_checks(quote, moment)
    if not all(c["passed"] for c in plan["checks"]):
        plan.update(status="INVALID_QUOTE", reason="; ".join(
            c["name"] + ": " + c["detail"] for c in plan["checks"] if not c["passed"]))
        return plan
    if limit is None:
        plan.update(status="NO_PRICE", reason="no valid quoted ask")
        return plan
    protection = protection_prices(limit, stop_premium)
    if protection is None:
        plan.update(status="INVALID_STOP", reason="positive protective stop and SL limit below entry required")
        return plan
    if engine_lots < 1 or not isinstance(lot_size, int) or lot_size < 1:
        plan.update(status="INVALID_SIZE", reason="positive engine lots and contract lot size required")
        return plan
    one_lot_cost = limit * lot_size + order_charges(limit, lot_size, BUY, settings)
    if _f(funds) is None:
        plan.update(status="FUNDS_UNKNOWN", reason="balance not fetched; sizing fails closed")
        return plan
    if lots < 1:
        why = (f"1 lot needs about Rs {one_lot_cost:,.0f}; balance Rs {funds:,.0f}"
               if one_lot_cost > funds else
               f"1 lot's risk exceeds {ctx.risk_percent}% of Rs {funds:,.0f}")
        plan.update(status="NOT_AFFORDABLE", reason=why)
        return plan
    qty = lots * lot_size
    plan["stop_trigger"], plan["stop_limit"] = protection
    entry_spot, target_spot = _f(paper_row.get("entry_spot")), _f(paper_row.get("target1"))
    delta = _f(delta)
    if (delta is not None and 0 < abs(delta) <= 1 and entry_spot is not None
            and target_spot is not None and delta * (target_spot - entry_spot) > 0):
        target = limit + delta * (target_spot - entry_spot)
        plan["target"] = round_tick(target, up=False)
        plan["target_basis"] = f"estimate: entry {limit} + |delta {delta:.2f}| x {abs(target_spot - entry_spot):.1f} spot pts"
    base = {"instrument_key": instrument, "quantity": qty, "product": "I", "validity": "DAY"}
    plan["orders"] = [dict(base, purpose="ENTRY", side=BUY, order_type="LIMIT", price=limit, trigger_price=None)]
    if plan["stop_trigger"]:
        plan["orders"].append(dict(base, purpose="STOP_LOSS", side=SELL, order_type="SL",
                                   price=plan["stop_limit"], trigger_price=plan["stop_trigger"]))
    if plan["target"]:
        plan["orders"].append(dict(base, purpose="TARGET", side=SELL, order_type="LIMIT",
                                   price=plan["target"], trigger_price=None))
    cost, risk = entry_cost_and_risk(limit, protection[1], qty, settings)
    plan.update(status="PLANNED", estimated_cost=round(cost, 2), estimated_stop_risk=round(risk, 2),
                reason=f"{lots} lot(s): cost including entry charges about Rs {cost:,.0f} of Rs {funds:,.0f}; "
                       f"SL-limit risk including round-trip charges about Rs {risk:,.0f}; fills not guaranteed")
    return plan


def read_csv(path):
    path = Path(path)
    if not path.exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def append_new(path, intents):
    """Append-only ledger keyed by intent_id; existing rows are never rewritten."""
    path = Path(path)
    existing = {row["intent_id"] for row in read_csv(path)}
    fresh = [i for i in intents if i.intent_id not in existing]
    if not fresh:
        return 0
    new_file = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        for intent in fresh:
            writer.writerow(intent.row())
    return len(fresh)
