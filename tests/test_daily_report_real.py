"""12 Nov 2026: the daily report shows the real account separately from paper."""
import json
from datetime import date

from app.config.settings import Settings, StorageConfig
from app.reports import daily_report
from app.storage.csv_store import CsvStore

DAY = date(2026, 11, 12)


def report(tmp_path, book=None, raw=None):
    folder = tmp_path / DAY.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    if book is not None or raw is not None:
        (folder / "live_state.json").write_text(raw if raw is not None else json.dumps(book), encoding="utf-8")
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)))
    summary = daily_report.build(settings, CsvStore(settings, DAY))
    return summary, daily_report.render(summary)


def trade(**fields):
    base = dict(symbol="NIFTY 25250 PE", state="CLOSED", entry_limit=196.55, entry_price=196.45, filled=65,
                remaining=0, sold=65, sold_value=65 * 195.30, charges=77.18)
    base.update(fields)
    return base


def test_paper_day_keeps_the_paper_footer(tmp_path):
    summary, text = report(tmp_path)
    assert summary.real is None and "PAPER TRADING ONLY - no orders were placed" in text
    assert "REAL ACCOUNT" not in text


def test_12_nov_real_day_is_reported_apart_from_paper(tmp_path):
    book = {"day": DAY.isoformat(), "halted": "", "done": "",
            "trades": [trade(symbol="NIFTY 25350 CE", state="NOT_FILLED", entry_price=0.0, filled=0, sold=0,
                             sold_value=0.0, charges=0.0, entry_limit=215.15), trade()]}
    summary, text = report(tmp_path, book)
    real = summary.real
    assert (real.entries_sent, real.filled, real.not_filled, real.closed) == (2, 1, 1, 1)
    assert round(real.realised_pnl) == -152
    assert any(line.startswith("Real realised P&L:") and line.endswith(" -152") for line in text.splitlines())
    assert "BUY at 215.15 not filled" in text
    assert "REAL ORDERS WERE PLACED" in text and "PAPER TRADING ONLY" not in text


def test_open_real_position_and_halt_are_called_out(tmp_path):
    book = {"halted": "ORDER_OUTCOME_UNKNOWN", "done": "",
            "trades": [trade(state="OPEN", sold=0, sold_value=0.0, remaining=65, charges=30.0)]}
    _, text = report(tmp_path, book)
    assert "STILL OPEN:" in text and "ORDER_OUTCOME_UNKNOWN" in text


def test_pending_entry_is_unresolved_not_filled_or_open(tmp_path):
    """Codex 12 Nov: a PENDING_ENTRY record is neither a fill nor open exposure."""
    book = {"halted": "", "done": "", "trades": [trade(state="PENDING_ENTRY", entry_price=0.0, filled=0, sold=0,
                                                      sold_value=0.0, remaining=0, charges=0.0)]}
    summary, text = report(tmp_path, book)
    assert (summary.real.pending, summary.real.filled, summary.real.open_at_close) == (1, 0, 0)
    assert "UNRESOLVED BUY:" in text and "STILL OPEN" not in text


def test_live_mode_without_orders_says_so(tmp_path):
    _, text = report(tmp_path, {"trades": [], "halted": "", "done": ""})
    assert "LIVE MODE - no real orders were placed today" in text


def test_unreadable_real_record_is_never_reported_as_paper_only(tmp_path):
    summary, text = report(tmp_path, raw="{not json")
    assert summary.real.unreadable and "UNREADABLE" in text and "PAPER TRADING ONLY" not in text


def test_dry_run_record_is_not_the_real_account(tmp_path):
    folder = tmp_path / DAY.isoformat()
    folder.mkdir(parents=True)
    (folder / "live_state_dry.json").write_text(json.dumps({"trades": [trade()]}), encoding="utf-8")
    summary, _ = report(tmp_path)
    assert summary.real is None
