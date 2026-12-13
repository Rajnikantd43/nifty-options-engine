"""Render alerts in the specified fixed-width layout.

Every numeric field prints either a real value or `n/a`. There is no branch in
this module that substitutes a plausible-looking default for a missing figure,
because an alert that silently invents an IV is worse than one that admits the
broker did not send it.

`PAPER TRADE ONLY` appears on every entry alert. That is not decoration: this
build has no order-placement code at all.
"""

from app.market_data.models import (
    Candidate, ContractChoice, Direction, EntryPlan, ExitReason, MarketSnapshot,
    PaperPosition, SignalDecision, AIDecision, Confidence,
)

WIDTH = 40
RULE = "=" * WIDTH


def _number(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    if digits == 0:
        return f"{value:,.0f}{suffix}"
    return f"{value:,.{digits}f}{suffix}"


def _lines(items, bullet: str = "- ", empty: str = "- none recorded") -> list[str]:
    if not items:
        return [empty]
    return [f"{bullet}{item}" for item in items]


def _numbered(items, empty: str = "1. no specific evidence recorded") -> list[str]:
    if not items:
        return [empty]
    return [f"{index}. {item}" for index, item in enumerate(items, start=1)]


def entry_alert(
    snapshot: MarketSnapshot,
    signal: SignalDecision,
    contract: ContractChoice,
    plan: EntryPlan,
    supporting: tuple[str, ...],
    conflicting: tuple[str, ...],
    ai: AIDecision | None = None,
    lots: int = 0,
    quantity: int = 0,
) -> str:
    """The CALL/PUT setup notification."""
    technical = snapshot.technical
    metrics = snapshot.option_metrics
    direction = "CALL" if signal.candidate is Candidate.CALL_CANDIDATE else "PUT"

    out: list[str] = [
        RULE,
        f"NIFTY OPTIONS - {direction} SETUP",
        RULE,
        "",
        f"Time:      {snapshot.timestamp:%Y-%m-%d %H:%M} IST",
        f"Candle:    {snapshot.candle_start:%H:%M} (closed)",
        f"Spot:      {_number(snapshot.spot)}",
        f"Regime:    {snapshot.regime}",
        f"Structure: {snapshot.structure.structure}",
        "",
        "TECHNICAL",
    ]

    vwap_label = "VWAP:" if technical.vwap_volume_weighted else "VWAP*:"
    out += [
        f"{vwap_label:<11}{_number(technical.vwap)}",
        f"{'EMA9:':<11}{_number(technical.ema_fast)}",
        f"{'EMA20:':<11}{_number(technical.ema_mid)}",
        f"{'EMA50:':<11}{_number(technical.ema_slow)}",
        f"{'RSI:':<11}{_number(technical.rsi)}",
        f"{'MACD:':<11}{_number(technical.macd, 3)}"
        f" (signal {_number(technical.macd_signal, 3)})",
        f"{'ATR:':<11}{_number(technical.atr)}",
    ]
    if not technical.vwap_volume_weighted:
        out.append("* index has no traded volume: anchored average price")

    out += [
        "",
        "OPTION CHAIN",
        f"{'PCR:':<22}{_number(metrics.pcr_oi, 3)}",
        f"{'Change-in-OI PCR:':<22}{_number(metrics.pcr_oi_change, 3)}",
        f"{'Major Put Support:':<22}{_number(metrics.put_support, 0)}",
        f"{'Major Call Resist.:':<22}{_number(metrics.call_resistance, 0)}",
        f"{'OI Shift:':<22}{metrics.bias}",
        f"{'ATM IV:':<22}{_number(metrics.atm_iv)}",
        f"{'ATM Straddle:':<22}{_number(metrics.atm_straddle)}",
        "",
        "WHY THIS ALERT",
    ]
    out += _numbered(supporting)

    out += ["", "CONFLICTING EVIDENCE"]
    out += _lines(conflicting, empty="- none recorded")

    out += [
        "",
        "CONTRACT",
        f"{'Expiry:':<12}{contract.expiry}",
        f"{'Strike:':<12}{_number(contract.strike, 0)}",
        f"{'Type:':<12}{contract.option_type} ({contract.moneyness})",
        f"{'Symbol:':<12}{contract.trading_symbol}",
        f"{'LTP:':<12}{_number(contract.last_price)}",
        f"{'Bid/Ask:':<12}{_number(contract.bid_price)} / {_number(contract.ask_price)}",
        f"{'Spread:':<12}{_number(contract.spread)}"
        f" ({_number(contract.spread_percent)}%)",
        f"{'OI:':<12}{_number(contract.open_interest, 0)}",
        f"{'Volume:':<12}{_number(float(contract.volume) if contract.volume is not None else None, 0)}",
        f"{'IV:':<12}{_number(contract.implied_volatility)}",
        f"{'Delta:':<12}{_number(contract.delta, 3)}",
        f"{'Theta:':<12}{_number(contract.theta, 2)}",
        "",
        "PLAN",
        f"{'Entry Zone:':<14}{_number(plan.entry_zone_low)} - {_number(plan.entry_zone_high)}",
        f"{'Invalidation:':<14}{_number(plan.invalidation)}",
        f"{'Stop:':<14}{_number(plan.stop)}",
        f"{'Target 1:':<14}{_number(plan.target1)}",
        f"{'Target 2:':<14}{_number(plan.target2)}",
        f"{'Reward/Risk:':<14}{_number(plan.reward_risk)}",
        f"{'Size:':<14}{lots} lot(s) / {quantity} units",
        "",
        "BASIS FOR THE PLAN",
    ]
    out += _lines(plan.basis)

    out += [
        "",
        f"Confidence: {signal.confidence}"
        f"  (evidence strength, not probability of profit)",
        f"Scores:     bullish {signal.bullish_score:.1f} / "
        f"bearish {signal.bearish_score:.1f} (weight sums)",
    ]

    if ai is not None and ai.available:
        out.append("")
        out.append("AI REVIEW")
        if ai.raw_valid:
            out.append(f"- decision {ai.decision}, confidence {ai.confidence}")
            out += _lines(ai.supporting_reasons[:2], empty="- no reasons given")
            if ai.risk_flags:
                out += [f"- risk flag: {flag}" for flag in ai.risk_flags[:2]]
            if ai.invalidation_conditions:
                out += [f"- invalidation: {item}"
                        for item in ai.invalidation_conditions[:2]]
        else:
            out.append(f"- output rejected: {ai.error}")

    if snapshot.gift_context:
        gift = snapshot.gift_context
        out += ["", "GIFT NIFTY (delayed supporting context)",
                f"Status: {gift.get('status', 'UNKNOWN')}"]
        if gift.get("status") == "AVAILABLE":
            out += [f"Quote time: {gift['quote_time']}"]
            for key, label in (("momentum", "Recent movement"),
                               ("since_prior_indian_close", "Since prior Indian close")):
                metric = gift.get(key, {})
                if metric.get("status") == "AVAILABLE":
                    out += [f"{label}: {metric['direction']} {metric['change_percent']:+.4f}%"]
                elif metric.get("status") == "NOT_APPLICABLE":
                    out += [f"{label}: not used intraday (GIFT tracks NIFTY itself)"]
                else:
                    out += [f"{label}: unavailable"]
    if snapshot.news_context:
        news = snapshot.news_context
        out += ["", "NEWS CONTEXT (limited company coverage)",
                f"Status: {news.get('status', 'UNKNOWN')}"]
        if news.get("status") == "AVAILABLE":
            for article in news.get("articles", [])[:3]:
                out += [f"- {article['heading']} (published {article['published_at']})",
                        f"  {article['article_link']}"]
    out += ["", "PAPER TRADE ONLY - no order was placed", RULE]
    return "\n".join(out)


def exit_alert(
    position: PaperPosition,
    snapshot: MarketSnapshot,
    reason: ExitReason,
    evidence: tuple[str, ...],
    current_premium: float | None,
    partial: bool = False,
) -> str:
    """The exit notification."""
    pnl = position.unrealised_pnl(current_premium)
    pnl_percent = position.unrealised_pnl_percent(current_premium)
    quantity = position.remaining_quantity
    quantity_label = "Quantity:           "
    if not position.is_open:
        quantity = position.quantity
        quantity_label = "Original quantity:  "
        pnl = position.total_pnl if position.exit_premium is not None else None
        cost = position.entry_premium * position.quantity
        pnl_percent = pnl / cost * 100 if pnl is not None and cost else None
    action = "PARTIAL EXIT" if partial else "EXIT PAPER POSITION"

    out = [
        RULE,
        "NIFTY OPTIONS - EXIT ALERT",
        RULE,
        "",
        f"Time:      {snapshot.timestamp:%Y-%m-%d %H:%M} IST",
        "",
        f"Original Position:  {position.direction}",
        f"Opened:             {position.opened_at:%H:%M}",
        f"Contract:           {position.contract.trading_symbol}",
        f"Instrument:         {position.contract.instrument_key}",
        "",
        f"Entry Premium:      {_number(position.entry_premium)}",
        f"Current Premium:    {_number(current_premium)}",
        f"{quantity_label}{quantity} units"
        f" ({position.lots} lot(s))",
        "",
        f"Underlying Entry:   {_number(position.entry_spot)}",
        f"Underlying Current: {_number(snapshot.spot)}",
        "",
        f"Paper P&L:          {_number(pnl, 0)}"
        f" ({_number(pnl_percent)}% on premium)",
    ]
    if not position.is_open and position.charges:
        out.append(f"Charges paid:       {_number(position.charges, 0)} (P&L is net of these)")
    if position.partial_pnl:
        out.append(f"Realised earlier:   {_number(position.partial_pnl, 0)}")

    out += [
        "",
        f"EXIT REASON:",
        f"{reason}",
        "",
        "Evidence:",
    ]
    out += _lines(evidence)

    out += [
        "",
        "Action:",
        action,
        "",
        "PAPER TRADE ONLY - no order was placed",
        RULE,
    ]
    return "\n".join(out)


UNDER_REVIEW_BANNER = (
    "ENGINE UNDER REVIEW - BACKTEST NEGATIVE",
    "On two years of real option prices this engine lost about",
    "0.15R per trade (training and test periods). Recorded for",
    "research only. Do not act on this alert.",
)


def under_review(subject: str, body: str) -> tuple[str, str]:
    """Mark an engine entry alert as coming from a strategy that failed testing."""
    banner = "\n".join([RULE, *UNDER_REVIEW_BANNER, RULE, ""])
    return subject.replace("[PAPER]", "[PAPER][UNDER REVIEW]", 1), banner + body


def subject_for_entry(signal: SignalDecision, snapshot: MarketSnapshot,
                      contract: ContractChoice) -> str:
    direction = "CALL" if signal.candidate is Candidate.CALL_CANDIDATE else "PUT"
    return (f"[PAPER] NIFTY {direction} setup - {contract.strike:.0f}"
            f"{contract.option_type} @ {snapshot.timestamp:%H:%M}")


def subject_for_exit(position: PaperPosition, reason: ExitReason,
                     snapshot: MarketSnapshot) -> str:
    return (f"[PAPER] NIFTY {position.direction} exit - {reason}"
            f" @ {snapshot.timestamp:%H:%M}")


def startup_banner(checks: list[tuple[str, str]], mode: str) -> str:
    """The pre-monitoring status block."""
    out = [RULE, "NIFTY OPTIONS ANALYZER", RULE, ""]
    width = max((len(name) for name, _ in checks), default=20) + 2
    for name, status in checks:
        out.append(f"{name + ':':<{width}}{status}")
    out += ["", "Mode:", mode, "", RULE]
    return "\n".join(out)


def console_line(snapshot: MarketSnapshot, text: str) -> str:
    """One compact operational line, e.g. `09:20 | NIFTY 24870 | NO TRADE`."""
    return f"{snapshot.timestamp:%H:%M} | NIFTY {snapshot.spot:,.0f} | {text}"
