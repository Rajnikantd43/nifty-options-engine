from pathlib import Path

from research.lab import adapters


def test_bounded_index_loader_uses_only_cutoff_month_and_regular_hours(tmp_path, monkeypatch):
    folder = tmp_path / "index"
    folder.mkdir()
    (folder / "NIFTY_5m_2024-12.csv").write_text(
        "timestamp,open,high,low,close\n"
        "2024-12-31T09:15:00+05:30,100,102,99,101\n"
        "2024-12-31T09:20:00+05:30,101,103,100,102\n"
        "2024-12-31T15:30:00+05:30,102,104,101,103\n",
        encoding="utf-8",
    )
    (folder / "NIFTY_5m_2025-01.csv").write_text(
        "timestamp,open,high,low,close\n"
        "2025-01-02T09:15:00+05:30,200,202,199,201\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(adapters, "HISTORY_DIR", tmp_path)

    days, quality = adapters._bounded_index("NIFTY", "2024-12-31")

    assert list(days) == ["2024-12-31"]
    assert len(days["2024-12-31"]) == 2
    assert [Path(item["path"]).name for item in quality["files"]] == ["NIFTY_5m_2024-12.csv"]
    assert quality["rows_used"] == 2
    assert quality["sessions"]["2024-12-31"]["bars"] == 2


def test_s1_default_parameters_match_explicit_registered_values(make_candle):
    from research import screen
    from research.screen import Day

    bars = []
    for index, minute in enumerate((15, 20, 25, 30, 35, 40, 45, 50, 55)):
        if index < 6:
            values = (100, 102, 98, 100)
        elif index == 6:
            values = (102, 110, 101, 109)
        elif index == 7:
            values = (109, 111, 99, 105)
        else:
            values = (105, 106, 104, 105)
        bars.append((f"2026-10-12T09:{minute:02d}:00+05:30", *values))
    bars.append(("2026-10-12T15:10:00+05:30", 105, 106, 104, 105))
    day = Day("2026-10-12", bars, [1.0] * len(bars), [100.0] * len(bars), 90, 20, None)

    assert screen.s1(day) == screen.s1(day, stop_cap_fraction=0.5, target_multiple=2.0)