"""End-of-day summary computed from the day's CSV files.

Statistical honesty is enforced here rather than left to the reader. One session
of a handful of trades cannot establish an edge, so the report:

* states the sample size next to every ratio,
* refuses to print a win rate or profit factor as though it were an expectation,
* and appends an explicit caveat that no profitability conclusion follows.

`profit_factor` is `None` rather than infinity when there are no losses, because
"infinite profit factor" from two winning trades is a meaningless number.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Sequence

from app.config.settings import Settings
from app.storage.csv_store import CsvStore
from app.utils.logging import get_logger
from app.utils.time_utils import IST

LOGGER = get_logger("report")

RULE = "=" * 40

# Durable outbox states (app.alerts.outbox) -> what the owner needs to know.
# ACKNOWLEDGED = the owner resolved an ambiguous SENDING record; delivery is not proven.
DELIVERY = {"DELIVERED": "delivered", "ACKNOWLEDGED": "acknowledged", "PENDING": "queued", "HELD": "queued",
            "SENDING": "uncertain", "FAILED": "failed", "EXPIRED": "failed", "WITHDRAWN": "withdrawn"}
TRADE_KINDS = ("ENTRY", "EXIT", "PARTIAL_EXIT")
# Outbox records carry `kind` only on the recoverable paths; a strict-policy exit is told
# by the subject the alert formatter writes (subject_for_entry / subject_for_exit, with
# tags such as [UNDER REVIEW] or [RECOVERED]). Partial exits use the exit subject.
TRADE_SUBJECT = re.compile(r"^\[PAPER\](?:\[[A-Z ]+\])* NIFTY \S* ?(?:setup|exit) - ")


def is_trade_alert(doc: dict) -> bool:
    return doc.get("kind") in TRADE_KINDS or bool(TRADE_SUBJECT.match(str(doc.get("subject") or "")))


def outbox_delivery(outbox: Path, day: date) -> dict[str, int]:
    """Trade-alert totals by durable state for records created on `day` (IST). Every
    folder is scanned (live, archive/*, unresolved/*): a recovered exit notice keeps its
    created_at but is archived under the later day it was requeued (carry_day). Each
    record id counts once."""
    totals = {name: 0 for name in ("delivered", "acknowledged", "queued", "uncertain", "failed",
                                   "withdrawn", "unknown")}
    seen: set[str] = set()
    folders = [outbox, *sorted(outbox.glob("archive/*")), *sorted(outbox.glob("unresolved/*"))]
    for folder in folders:
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                created = datetime.fromtimestamp(float(doc["created_at"]), IST).date()
            except (OSError, ValueError, TypeError, KeyError):
                continue
            if created != day or not is_trade_alert(doc) or doc.get("id") in seen:
                continue
            seen.add(doc.get("id"))
            totals[DELIVERY.get(doc.get("state"), "unknown")] += 1
    return totals


def _float(text: str | None) -> float | None:
    if text is None or text == "":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return None if value != value else value


@dataclass
class RealAccount:
    """12 Nov 2026: the first real session's report showed only paper P&L (-837) and ended
    "no orders were placed", while the real account traded (-152). Real orders are reported
    separately, from the executor's own record (live_state.json), never mixed with paper."""

    entries_sent: int = 0
    filled: int = 0
    not_filled: int = 0
    pending: int = 0                   # entry BUY still unresolved at the close of the record
    closed: int = 0
    open_at_close: int = 0
    realised_pnl: float = 0.0
    charges: float = 0.0
    halted: str = ""
    done: str = ""
    unreadable: str = ""
    trades: tuple[str, ...] = ()


def real_account(folder: Path) -> RealAccount | None:
    """None when the day has no real-order record (paper mode writes live_state_dry.json)."""
    path = folder / "live_state.json"
    if not path.exists():
        return None
    try:
        book = json.loads(path.read_text(encoding="utf-8"))
        trades = list(book.get("trades") or [])
    except (OSError, ValueError, AttributeError) as error:
        return RealAccount(unreadable=type(error).__name__)
    real = RealAccount(halted=str(book.get("halted") or ""), done=str(book.get("done") or ""))
    lines = []
    for trade in trades:
        real.entries_sent += 1
        state = trade.get("state")
        symbol = trade.get("symbol") or "?"
        if state == "NOT_FILLED":
            real.not_filled += 1
            lines.append(f"{symbol}: BUY at {_float(str(trade.get('entry_limit'))) or 0:,.2f} not filled")
            continue
        if state == "PENDING_ENTRY":
            # Codex 12 Nov: an unresolved BUY is neither a fill nor an open position.
            real.pending += 1
            lines.append(f"{symbol}: BUY at {_float(str(trade.get('entry_limit'))) or 0:,.2f} UNRESOLVED "
                         "- check the Upstox order book")
            continue
        real.filled += 1
        entry = _float(str(trade.get("entry_price"))) or 0.0
        sold = int(trade.get("sold") or 0)
        sold_value = _float(str(trade.get("sold_value"))) or 0.0
        charges = _float(str(trade.get("charges"))) or 0.0
        pnl = sold_value - sold * entry - charges
        real.realised_pnl += pnl
        real.charges += charges
        if state == "CLOSED":
            real.closed += 1
            lines.append(f"{symbol} x{trade.get('filled')}: bought {entry:,.2f}, sold avg "
                         f"{sold_value / sold if sold else 0:,.2f}, net {pnl:,.0f}")
        else:
            real.open_at_close += 1
            lines.append(f"{symbol} x{trade.get('remaining')}: STILL OPEN (bought {entry:,.2f})")
    real.trades = tuple(lines)
    return real


@dataclass
class DailySummary:
    day: date
    analysis_cycles: int = 0
    call_candidates: int = 0
    put_candidates: int = 0
    no_trade_decisions: int = 0
    no_candidate_cycles: int = 0
    signals_blocked: int = 0
    alerts_sent: int = 0
    entry_alerts: int = 0
    exit_alerts: int = 0
    paper_trades: int = 0
    open_at_close: int = 0
    wins: int = 0
    losses: int = 0
    scratches: int = 0
    gross_profit: float = 0.0
    gross_loss: float = 0.0
    net_pnl: float = 0.0
    # Brokerage, taxes and fees already deducted from every trade's P&L.
    charges: float = 0.0
    win_rate: float | None = None
    average_win: float | None = None
    average_loss: float | None = None
    profit_factor: float | None = None
    expectancy: float | None = None
    max_drawdown: float = 0.0
    best_trade: float | None = None
    worst_trade: float | None = None
    # Trade-alert delivery from the durable outbox (alerts.csv records intent only).
    delivery: dict[str, int] = field(default_factory=dict)
    exit_reasons: dict[str, int] = field(default_factory=dict)
    blocking_reasons: dict[str, int] = field(default_factory=dict)
    notes: tuple[str, ...] = ()
    # The real account (PAPER_MODE=false), from the day's live_state.json; None = no real record.
    real: "RealAccount | None" = None

    @property
    def sample_is_meaningful(self) -> bool:
        """Deliberately strict. Nothing below this is worth drawing a line through."""
        return self.paper_trades >= 30


def build(settings: Settings, store: CsvStore) -> DailySummary:
    """Compute the day's summary from what was actually persisted."""
    summary = DailySummary(day=store.day)

    # One candle is one analysis cycle. A candle can appear more than once if a
    # session was restarted, or if two sessions briefly overlapped, so the
    # newest row for each candle wins rather than inflating every count.
    raw_signals = store.read("signals.csv")
    by_candle: dict[str, dict[str, str]] = {}
    intracycle_exits = 0
    for row in raw_signals:
        key = row.get("candle_start") or row.get("timestamp") or ""
        if key in by_candle and row.get('final_decision') == 'EXIT_ALERT' and row.get('timestamp') != by_candle[key].get('timestamp'):
            intracycle_exits += 1
            continue
        by_candle[key] = row
    signals = list(by_candle.values())
    duplicates = len(raw_signals) - len(signals) - intracycle_exits

    summary.analysis_cycles = len(signals)
    for row in signals:
        candidate = row.get("candidate", "")
        if candidate == "CALL_CANDIDATE":
            summary.call_candidates += 1
        elif candidate == "PUT_CANDIDATE":
            summary.put_candidates += 1
        else:
            summary.no_candidate_cycles += 1
        if row.get("final_decision") == "NO_TRADE":
            summary.no_trade_decisions += 1
        if row.get("final_decision") == "SIGNAL_BLOCKED":
            summary.signals_blocked += 1
            for reason in (row.get("risk_reasons") or "").split(" | "):
                cleaned = reason.strip()
                if cleaned:
                    summary.blocking_reasons[cleaned] = (
                        summary.blocking_reasons.get(cleaned, 0) + 1)

    alerts = store.read("alerts.csv")
    summary.entry_alerts = sum(1 for row in alerts if row.get("kind") == "ENTRY")
    summary.exit_alerts = sum(1 for row in alerts
                              if row.get("kind") in ("EXIT", "PARTIAL_EXIT"))
    # 30 Oct (review R8): queued alerts are written as delivered=false/channels=outbox and
    # delivered later; their delivery lives in the durable outbox records. When the day has
    # outbox trade records they alone decide trade-alert delivery (a CSV row can also say
    # delivered=true for the same alert, so the two are never added); otherwise (days
    # before the outbox) the CSV is the record.
    try:
        summary.delivery = outbox_delivery(settings.storage.data_path() / "alert_outbox", store.day)
    except (AttributeError, OSError):
        summary.delivery = {}
    delivered_rows = [row for row in alerts if row.get("delivered") == "true"]
    if any(summary.delivery.values()):
        summary.alerts_sent = (summary.delivery["delivered"]
                               + sum(1 for row in delivered_rows if row.get("kind") not in TRADE_KINDS))
    else:
        summary.alerts_sent = len(delivered_rows)

    # A position can be journalled more than once; the newest row per id wins.
    latest: dict[str, dict[str, str]] = {}
    for row in store.read("paper_trades.csv"):
        key = row.get("position_id") or ""
        if key:
            latest[key] = row

    results: list[float] = []
    unpriced = 0
    for row in latest.values():
        if row.get("status") != "CLOSED":
            summary.open_at_close += 1
            continue
        if not row.get("exit_premium"):
            unpriced += 1
            continue
        pnl = _float(row.get("total_pnl"))
        if pnl is None:
            continue
        results.append(pnl)
        summary.charges += _float(row.get("charges")) or 0.0
        reason = row.get("exit_reason") or "UNKNOWN"
        summary.exit_reasons[reason] = summary.exit_reasons.get(reason, 0) + 1

    summary.paper_trades = len(results)
    wins = [value for value in results if value > 0]
    losses = [value for value in results if value < 0]
    summary.wins = len(wins)
    summary.losses = len(losses)
    summary.scratches = len(results) - len(wins) - len(losses)
    summary.gross_profit = sum(wins)
    summary.gross_loss = sum(losses)
    summary.net_pnl = sum(results)

    if results:
        summary.win_rate = len(wins) / len(results) * 100.0
        summary.best_trade = max(results)
        summary.worst_trade = min(results)
        summary.expectancy = summary.net_pnl / len(results)
    if wins:
        summary.average_win = summary.gross_profit / len(wins)
    if losses:
        summary.average_loss = summary.gross_loss / len(losses)
        # Only meaningful when there is a loss to divide by.
        summary.profit_factor = summary.gross_profit / abs(summary.gross_loss)

    summary.max_drawdown = _max_drawdown(results)
    root = getattr(store, "root", None)
    summary.real = real_account(Path(root)) if root is not None else None

    notes: list[str] = []
    if unpriced:
        notes.append(f"{unpriced} closed position(s) have no exit quote; excluded from P&L statistics")
    if not summary.sample_is_meaningful:
        notes.append(f"{summary.paper_trades} trade(s) is far too small a sample "
                     "to evaluate this strategy")
    if summary.open_at_close:
        notes.append(f"{summary.open_at_close} position(s) were still open when "
                     "the report was built")
    if summary.profit_factor is None and wins:
        notes.append("profit factor is undefined with no losing trades")
    if duplicates:
        notes.append(f"{duplicates} duplicate signal row(s) collapsed by candle; "
                     "a restart or overlapping session wrote the same candle twice")
    summary.notes = tuple(notes)
    if intracycle_exits:
        summary.notes += (f"{intracycle_exits} intracycle exit event(s) counted separately from scheduled analysis cycles",)
    return summary


def _max_drawdown(results: Sequence[float]) -> float:
    """Largest peak-to-trough decline of the cumulative P&L curve."""
    peak = 0.0
    running = 0.0
    worst = 0.0
    for value in results:
        running += value
        peak = max(peak, running)
        worst = min(worst, running - peak)
    return worst


def performance_row(summary: DailySummary) -> tuple[object, ...]:
    """Matches storage.csv_store.PERFORMANCE_HEADER."""
    return (
        summary.day.isoformat(), summary.analysis_cycles, summary.call_candidates,
        summary.put_candidates, summary.no_trade_decisions, summary.signals_blocked,
        summary.alerts_sent, summary.paper_trades, summary.wins, summary.losses,
        summary.net_pnl + summary.charges, summary.net_pnl,
        summary.win_rate, summary.average_win, summary.average_loss,
        summary.profit_factor, summary.expectancy, summary.max_drawdown,
        summary.best_trade, summary.worst_trade, summary.notes,
    )


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,.0f}"


def _ratio(value: float | None, suffix: str = "") -> str:
    return "n/a" if value is None else f"{value:,.2f}{suffix}"


def render(summary: DailySummary) -> str:
    """The human-readable end-of-day block."""
    out = [
        RULE,
        "NIFTY OPTIONS - DAILY SUMMARY",
        RULE,
        "",
        f"Date: {summary.day.isoformat()}",
        "",
        "ACTIVITY",
        f"{'Analysis cycles:':<24}{summary.analysis_cycles}",
        f"{'CALL candidates:':<24}{summary.call_candidates}",
        f"{'PUT candidates:':<24}{summary.put_candidates}",
        f"{'NO_TRADE decisions:':<24}{summary.no_trade_decisions}",
        f"{'No-candidate cycles:':<24}{summary.no_candidate_cycles}",
        f"{'Signals blocked:':<24}{summary.signals_blocked}",
        f"{'Entry alerts:':<24}{summary.entry_alerts}",
        f"{'Exit alerts:':<24}{summary.exit_alerts}",
        f"{'Alert emails sent:':<24}{summary.alerts_sent}",
        f"{'Paper trades closed:':<24}{summary.paper_trades}",
    ]
    pending = {("acknowledged (delivery unproven)" if k == "acknowledged" else k): v
               for k, v in summary.delivery.items() if k not in ("delivered", "withdrawn") and v}
    if pending:
        out.append(f"{'Not yet delivered:':<24}" + ", ".join(f"{v} {k}" for k, v in pending.items()))
    if summary.open_at_close:
        out.append(f"{'Still open:':<24}{summary.open_at_close}")

    out += [
        "",
        "PAPER RESULTS",
        f"{'Wins / losses:':<24}{summary.wins} / {summary.losses}",
        f"{'Winning trades net:':<24}{_money(summary.gross_profit)}",
        f"{'Losing trades net:':<24}{_money(summary.gross_loss)}",
        f"{'Charges paid:':<24}{_money(summary.charges)}",
        f"{'Net simulated P&L:':<24}{_money(summary.net_pnl)}",
        f"{'Win rate:':<24}{_ratio(summary.win_rate, '%')}"
        f"  (n={summary.paper_trades})",
        f"{'Average win:':<24}{_money(summary.average_win)}",
        f"{'Average loss:':<24}{_money(summary.average_loss)}",
        f"{'Profit factor:':<24}{_ratio(summary.profit_factor)}",
        f"{'Expectancy per trade:':<24}{_money(summary.expectancy)}",
        f"{'Max drawdown:':<24}{_money(summary.max_drawdown)}",
        f"{'Best trade:':<24}{_money(summary.best_trade)}",
        f"{'Worst trade:':<24}{_money(summary.worst_trade)}",
    ]

    real = summary.real
    if real is not None:
        out += ["", "REAL ACCOUNT (Upstox orders)"]
        if real.unreadable:
            out.append(f"Real order record UNREADABLE ({real.unreadable}): check the Upstox app")
        else:
            out += [
                f"{'Entries sent:':<24}{real.entries_sent} ({real.filled} filled, {real.not_filled} not filled)",
                f"{'Charges paid:':<24}{_money(real.charges)}",
                f"{'Real realised P&L:':<24}{_money(real.realised_pnl)}",
            ]
            if real.open_at_close:
                out.append(f"{'STILL OPEN:':<24}{real.open_at_close} - check the Upstox app")
            if real.pending:
                out.append(f"{'UNRESOLVED BUY:':<24}{real.pending} - check the Upstox order book")
            if real.halted:
                out.append(f"{'Halted:':<24}{real.halted}")
            if real.done:
                out.append(f"{'Day finished:':<24}{real.done}")
            out += [f"- {line}" for line in real.trades]

    if summary.exit_reasons:
        out += ["", "EXIT REASONS"]
        for reason, count in sorted(summary.exit_reasons.items(),
                                    key=lambda item: -item[1]):
            out.append(f"- {reason}: {count}")

    if summary.blocking_reasons:
        out += ["", "TOP BLOCKING REASONS"]
        for reason, count in sorted(summary.blocking_reasons.items(),
                                    key=lambda item: -item[1])[:5]:
            out.append(f"- {reason} ({count})")

    if summary.notes:
        out += ["", "NOTES"]
        out += [f"- {note}" for note in summary.notes]

    out += [
        "",
        "These figures describe ONE simulated session. They do not establish",
        "that this strategy is profitable, and no edge should be inferred from",
        "them. Trade P&L is net of modelled brokerage, taxes and fees, but",
        "excludes slippage beyond the modelled spread.",
        "",
        _mode_line(real),
        RULE,
    ]
    return "\n".join(out)


def _mode_line(real: RealAccount | None) -> str:
    if real is None:
        return "PAPER TRADING ONLY - no orders were placed"
    if real.unreadable or real.entries_sent:
        return "REAL ORDERS WERE PLACED - see REAL ACCOUNT; the paper results above are simulated"
    return "LIVE MODE - no real orders were placed today"


def write(settings: Settings, store: CsvStore) -> DailySummary:
    """Build the summary and append it to performance.csv."""
    summary = build(settings, store)
    store.append_one("performance.csv", performance_row(summary))
    LOGGER.info("Daily summary written for %s", summary.day.isoformat())
    return summary
