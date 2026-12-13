"""Registered brief evaluation: blindness, eligibility and measures (synthetic data only)."""

import csv
from datetime import date, datetime, timedelta

import pytest

from research import brief_evaluation as be

FIELDS = ["day", "generated_at", "recorded_at", "lean_version", "prev_close", "implied_open",
          "gap_call", "gap_state", "lean", "score", "active", "news_score", "news_events",
          "news_weight", "sources_state", "record_hash"]


def _days(n, start=date(2026, 10, 20)):
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5 and day.isoformat() not in be.NSE_CLOSED:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _write_history(root, sessions):
    """sessions: {day: (open, close)} -> a published month file with 75 complete bars per day."""
    (root / "index").mkdir(parents=True, exist_ok=True)
    (root / "staging" / "index").mkdir(parents=True, exist_ok=True)
    by_month = {}
    for day, (open_, close) in sessions.items():
        by_month.setdefault(day[:7], []).append((day, open_, close))
    for month, items in by_month.items():
        with open(root / "index" / f"NIFTY_5m_{month}.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["timestamp", "open", "high", "low", "close"])
            for day, open_, close in items:
                start = datetime.fromisoformat(f"{day}T09:15:00+05:30")
                for i in range(be.SLOTS):
                    price_open = open_ if i == 0 else close
                    writer.writerow([(start + timedelta(minutes=5 * i)).isoformat(),
                                     price_open, max(price_open, close), min(price_open, close), close])


def _row(day, lean="UP", implied=100.0, gap_call="UP", news=0.5, weight=10, hour="09:00:05", version=be.COHORT_VERSION):
    stamp = f"{day}T{hour}+05:30"
    return {"day": day, "generated_at": stamp, "recorded_at": stamp, "lean_version": version,
            "prev_close": "", "implied_open": "" if implied is None else implied, "gap_call": gap_call,
            "gap_state": "OK" if implied is not None else "UNAVAILABLE", "lean": lean, "score": 2,
            "active": 4, "news_score": news, "news_events": 5, "news_weight": weight,
            "sources_state": "OK", "record_hash": "x"}


def _write_ledger(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_counts_only_before_thirty_sessions(tmp_path, capsys):
    days = _days(12)
    _write_history(tmp_path / "h", {d: (100.0 + i, 101.0 + i) for i, d in enumerate(days)})
    _write_ledger(tmp_path / "ledger.csv", [_row(d) for d in days[1:]])
    assert be.main(["--ledger", str(tmp_path / "ledger.csv"), "--history", str(tmp_path / "h")]) == 0
    out = capsys.readouterr().out
    assert "BLIND" in out and "11/30" in out
    for word in ("hit", "error", "rho", "useful", "USEFUL"):
        assert word not in out


def test_release_refused_until_thirty_sessions(tmp_path):
    days = _days(20)
    official = be.sessions(_history(tmp_path, days))
    rows = [_row(d) for d in days[1:]]
    with pytest.raises(SystemExit, match="blind"):
        be.release("first", rows, _ledger(tmp_path, rows), official, tmp_path / "eval")
    assert not (tmp_path / "eval").exists()


def _history(tmp_path, days, moves=None):
    sessions = {}
    for i, d in enumerate(days):
        open_ = 1000.0 + 10 * i
        sessions[d] = (open_, open_ + (moves[i] if moves else 5.0))
    _write_history(tmp_path / "h", sessions)
    return be.official_bars(tmp_path / "h")


def _ledger(tmp_path, rows):
    path = tmp_path / "ledger.csv"
    _write_ledger(path, rows)
    return path


def test_release_scores_exactly_first_thirty_and_only_once(tmp_path):
    days = _days(36)
    official = be.sessions(_history(tmp_path, days))
    rows = [_row(d, implied=official[d][0] + 1) for d in days[1:]]       # 35 admitted
    record = be.release("brief-v21", rows, _ledger(tmp_path, rows), official, tmp_path / "eval")
    assert record["result"]["sessions"] == 30 and record["days"] == days[1:31]
    assert (tmp_path / "eval" / "brief-v21.json").exists()
    with pytest.raises(SystemExit, match="already claimed"):
        be.release("another", rows, tmp_path / "ledger.csv", official, tmp_path / "eval")


def test_claim_without_result_or_journal_still_refuses_a_second_release(tmp_path):
    days = _days(32)
    official = be.sessions(_history(tmp_path, days))
    rows = [_row(d) for d in days[1:]]
    ledger_path = _ledger(tmp_path, rows)
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / be.CLAIM).write_text('{"release":"crashed"}', encoding="utf-8")
    with pytest.raises(SystemExit, match="already claimed"):
        be.release("retry", rows, ledger_path, official, tmp_path / "eval")
    assert not (tmp_path / "eval" / "retry.json").exists()


def test_incomplete_previous_session_keeps_the_session_but_not_its_gap(tmp_path):
    days = _days(4)
    bars = _history(tmp_path, days)
    del bars[days[1]]["12:00"]
    official = be.sessions(bars)
    sample, counts = be.cohort([_row(d) for d in days[1:]], official)
    assert counts["no_official_session"] == 1 and counts["previous_incomplete"] == 1
    # The registered sample is unchanged; only the gap baseline is unavailable, never an older close.
    assert [(r["day"], prev) for r, _, prev in sample] == [(days[2], None), (days[3], official[days[2]][1])]
    result = be.evaluate(sample)
    assert result["gap"]["unavailable_by_state"] == {"PREVIOUS_CLOSE_UNAVAILABLE": 1}
    assert result["gap"]["scored"] == 1 and result["lean"]["scored"] == 2


def test_session_wholly_missing_from_store_is_never_bridged_even_on_a_small_move(tmp_path):
    days = _days(4)
    bars = _history(tmp_path, days)
    del bars[days[2]]                                                     # store lost a whole session
    official = be.sessions(bars)
    rows = [_row(d) for d in (days[1], days[3])]
    for row in rows:
        row["prev_close"] = ""                                            # the ledger value is never relied on
    sample, counts = be.cohort(rows, official)
    assert counts["previous_missing"] == 1
    assert [(r["day"], prev is None) for r, _, prev in sample] == [(days[1], False), (days[3], True)]
    news = be.evaluate(sample)["news"]
    assert news["scored"] == 2 and news["scored_gap"] == 1


def test_stale_ledger_previous_close_does_not_change_the_official_baseline(tmp_path):
    days = _days(3)
    official = be.sessions(_history(tmp_path, days))
    row = _row(days[2])
    row["prev_close"] = official[days[0]][1]                              # the brief used an older close
    sample, counts = be.cohort([row], official)
    assert sample[0][2] == official[days[1]][1] and counts["previous_missing"] == 0


def test_calendar_skips_weekends_holidays_and_the_sunday_muhurat_session():
    assert be.expected_previous_session("2026-11-09") == "2026-11-06"     # Sat, Sun (Muhurat) skipped
    assert be.expected_previous_session("2026-11-11") == "2026-11-09"     # 10 Nov Diwali-Balipratipada
    assert be.expected_previous_session("2026-10-21") == "2026-10-19"     # 20 Oct Dussehra
    assert be.expected_previous_session("2027-01-04") is None             # beyond the frozen calendar


def test_weekend_special_session_in_store_is_not_the_previous_session(tmp_path):
    days = ["2026-11-06", "2026-11-09"]
    bars = _history(tmp_path, days)
    bars["2026-11-08"] = dict(bars["2026-11-06"])                         # a Muhurat-style Sunday session
    official = be.sessions(bars)
    sample, _ = be.cohort([_row("2026-11-09")], official)
    assert sample[0][2] == official["2026-11-06"][1]


def test_majority_rate_does_not_count_flat_days_as_down(tmp_path):
    days = _days(11)
    moves = [-5.0] * 6 + [0.0] * 3 + [5.0] * 2                          # scored days: 5 down, 3 flat, 2 up
    official = be.sessions(_history(tmp_path, days, moves))
    rows = [_row(d, lean="DOWN") for d in days[1:]]
    lean = be.evaluate(be.cohort(rows, official)[0])["lean"]
    assert lean["scored"] == 10 and lean["flat_days"] == 3 and lean["hits"] == 5
    assert lean["majority_rate"] == pytest.approx(5 / 10)                 # not (10 - 2) / 10


def test_late_and_other_version_rows_are_not_admitted():
    assert be.admitted(_row("2026-10-22"))[0]
    assert be.admitted(_row("2026-10-22", hour="09:15:00")) == (False, "late")
    assert be.admitted(_row("2026-10-22", hour="09:14:59.999"))[0]
    assert be.admitted(_row("2026-10-22", version="lean-v2-2026-10-21")) == (False, "version")
    assert be.admitted(_row("2026-10-20")) == (False, "version")          # before the cohort start
    naive = _row("2026-10-22")
    naive["generated_at"] = "2026-10-22T09:00:05"
    assert be.admitted(naive) == (False, "late")                         # no time zone: not admitted


def test_holiday_or_missing_bars_do_not_count_and_incomplete_day_is_excluded(tmp_path):
    days = _days(5)
    bars = _history(tmp_path, days)
    del bars[days[2]]["12:00"]                                            # one missing bar
    official = be.sessions(bars)
    assert official[days[2]] is None
    sample, counts = be.cohort([_row(d) for d in days[1:]], official)
    assert counts["no_official_session"] == 1 and all(r["day"] != days[2] for r, _, _ in sample)


def test_gap_measure_against_naive_previous_close(tmp_path):
    days = _days(31)
    official = be.sessions(_history(tmp_path, days))
    rows = []
    for d in days[1:]:
        rows.append(_row(d, implied=official[d][0] - 2))                 # always 2 pts off
    sample, _ = be.cohort(rows, official)
    result = be.evaluate(sample)
    # Each open is 10 pts above the previous close (5 pt move + 5 pt gap), so naive error is 5.
    assert result["gap"]["mean_abs_error_implied"] == pytest.approx(2)
    assert result["gap"]["mean_abs_error_naive"] == pytest.approx(5)
    assert result["gap"]["ci95"][1] < 0 and result["gap"]["useful"]


def test_unavailable_gap_is_counted_not_scored(tmp_path):
    days = _days(31)
    official = be.sessions(_history(tmp_path, days))
    rows = [_row(d, implied=None, gap_call="") for d in days[1:]]
    result = be.evaluate(be.cohort(rows, official)[0])
    assert result["gap"]["scored"] == 0 and result["gap"]["unavailable_by_state"] == {"UNAVAILABLE": 30}
    assert not result["gap"]["useful"]


def test_lean_hit_rate_mixed_and_flat_days(tmp_path):
    days = _days(31)
    moves = [5.0] * 31
    moves[3] = 0.0                                                       # a flat day
    official = be.sessions(_history(tmp_path, days, moves))
    rows = [_row(d, lean="UP") for d in days[1:]]
    rows[0]["lean"] = "MIXED"
    result = be.evaluate(be.cohort(rows, official)[0])["lean"]
    assert result["mixed"] == 1 and result["scored"] == 29 and result["flat_days"] == 1
    assert result["hits"] == 28
    # Every non-flat day closed up, so the majority class is as good as the lean: not useful.
    assert not result["useful"]


def test_wilson_and_spearman_reference_values():
    low, high = be.wilson(20, 30)
    assert low == pytest.approx(0.4878, abs=1e-3) and high == pytest.approx(0.8077, abs=1e-3)
    assert be.wilson(0, 0) == (None, None)
    assert be.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert be.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert be.spearman([1, 1, 1], [1, 2, 3]) is None


def test_news_needs_weight_and_reports_low_weight_days(tmp_path):
    days = _days(31)
    official = be.sessions(_history(tmp_path, days))
    rows = [_row(d, weight=3) for d in days[1:]]
    result = be.evaluate(be.cohort(rows, official)[0])["news"]
    assert result["scored"] == 0 and result["below_weight"] == 30 and not result["useful"]


def test_published_day_is_never_mixed_with_a_staging_snapshot(tmp_path):
    days = _days(3)
    _history(tmp_path, days)
    staged = tmp_path / "h" / "staging" / "index" / f"NIFTY_5m_{days[0][:7]}__20990101T000000Z__abc.csv"
    with open(staged, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close"])
        writer.writerow([f"{days[0]}T09:15:00+05:30", 1, 1, 1, 1])
    bars = be.official_bars(tmp_path / "h")
    assert float(bars[days[0]]["09:15"]["open"]) == 1000.0
