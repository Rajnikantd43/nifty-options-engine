import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import claude_chart_snapshot as chart  # noqa: E402
from app.alerts.email import EmailNotifier  # noqa: E402
from app.config.settings import AlertConfig  # noqa: E402

DAY = "2026-10-13"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _write_session(data_dir, stamps):
    folder = data_dir / DAY
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["timestamp,instrument_key,interval_minutes,open,high,low,close,volume,turnover,tick_count,closed"]
    for k, (hhmm, c) in enumerate(stamps):
        lines.append(f"{DAY}T{hhmm}:00+05:30,NSE_INDEX|Nifty 50,5,{c},{c + 2},{c - 2},{c + 1},0,0,0,true")
    (folder / "candles_5m.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def session(tmp_path):
    stamps = [("14:00", 22550), ("14:05", 22560), ("14:10", 22570), ("14:15", 22580),
              ("14:20", 22590), ("14:25", 22600), ("14:30", 22610),
              ("15:10", 22700), ("15:15", 22702)]  # 15:15 is synthetic after the cut-off
    _write_session(tmp_path, stamps)
    return tmp_path


def test_load_bars_stops_at_cutoff_and_at_as_of(session):
    bars = chart.load_bars(DAY, "14:25", data_dir=session)
    clocks = [b[0] for b in bars]
    # a bar is closed only once its 5 minutes have passed: 14:25 is still forming at 14:25
    assert clocks[-1] == "14:20"
    later = chart.load_bars(DAY, "15:30", data_dir=session)
    assert [b[0] for b in later][-1] == "15:10"  # 15:15 is excluded as synthetic


def test_render_writes_a_png_with_levels(session, tmp_path):
    out = tmp_path / "chart.png"
    chart.render(DAY, "14:30", out, direction="LONG", entry=22590.2, stop=22560,
                 target=22651, entry_time="14:20", data_dir=session)
    data = out.read_bytes()
    assert data.startswith(PNG_MAGIC)
    assert len(data) > 5000


def test_render_without_levels_still_draws(session, tmp_path):
    out = tmp_path / "plain.png"
    chart.render(DAY, "14:30", out, data_dir=session)
    assert out.read_bytes().startswith(PNG_MAGIC)


def test_render_refuses_a_session_with_no_closed_bars(session, tmp_path):
    with pytest.raises(SystemExit):
        chart.render(DAY, "09:15", tmp_path / "x.png", data_dir=session)


def test_email_carries_the_chart_as_an_image_attachment(tmp_path):
    config = AlertConfig(channels=("email",), smtp_host="smtp.example.com", smtp_port=587,
                         smtp_username="user", smtp_password="pw",
                         email_from="from@example.com", email_to=("to@example.com",))
    png = PNG_MAGIC + b"\x00" * 64
    captured = []
    notifier = EmailNotifier(config, transport=lambda message, cfg: captured.append(message))
    result = notifier.send("subject", "body", [("chart.png", png, "image", "png")])
    assert result.delivered is True
    parts = list(captured[0].iter_attachments())
    assert len(parts) == 1
    assert parts[0].get_content_type() == "image/png"
    assert parts[0].get_filename() == "chart.png"


def test_email_without_attachments_is_unchanged():
    config = AlertConfig(channels=("email",), smtp_host="smtp.example.com", smtp_port=587,
                         smtp_username="user", smtp_password="pw",
                         email_from="from@example.com", email_to=("to@example.com",))
    captured = []
    EmailNotifier(config, transport=lambda m, c: captured.append(m)).send("s", "b")
    assert list(captured[0].iter_attachments()) == []
