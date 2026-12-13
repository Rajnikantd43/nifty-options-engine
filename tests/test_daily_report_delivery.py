"""30 Oct 2026 (review R8): queued trade alerts are written to alerts.csv as
delivered=false / channels=outbox and delivered later, so the daily report takes
delivery from the durable outbox records (stable ids), not from the CSV."""
import json
from datetime import date, datetime

from app.reports import daily_report
from app.storage.csv_store import CsvStore
from app.utils.time_utils import IST
from tests.test_engine import settings_for

DAY = date(2026, 10, 29)


def at(clock, day=DAY):
    return datetime.fromisoformat(f"{day.isoformat()}T{clock}:00").replace(tzinfo=IST).timestamp()


def record(folder, rid, kind, state, created, subject="s"):
    folder.mkdir(parents=True, exist_ok=True)
    doc = {"id": rid, "state": state, "created_at": created, "subject": subject}
    if kind is not None:
        doc["kind"] = kind
    (folder / f"{rid}.json").write_text(json.dumps(doc), encoding="utf-8")


def alerts_row(store, kind, channels, delivered):
    store.append_one("alerts.csv", ("2026-10-29T10:25:02+05:30", kind, "CALL", "NSE_FO|1", 22800, "CE",
                                    178.85, 22820.15, channels, delivered, "", "subject"))


def test_queued_alerts_delivered_by_the_outbox_are_counted_as_sent(tmp_path):
    settings = settings_for(tmp_path)
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    for kind in ("ENTRY", "EXIT", "ENTRY", "EXIT"):
        alerts_row(store, kind, "outbox", "false")                 # what 29 Oct looked like
    outbox = settings.storage.data_path() / "alert_outbox"
    archive = outbox / "archive" / DAY.isoformat()
    for i, kind in enumerate(("ENTRY", "EXIT", "ENTRY", "EXIT")):
        record(archive, f"t{i}", kind, "DELIVERED", at("10:25"))
    record(archive, "ops", None, "DELIVERED", at("14:10"))          # shadow/ops email: not a trade alert
    record(outbox, "t0", "ENTRY", "DELIVERED", at("10:25"))         # same id seen twice: counted once
    record(outbox, "other-day", "ENTRY", "DELIVERED", at("10:25", date(2026, 10, 28)))
    summary = daily_report.build(settings, store)
    assert summary.entry_alerts == 2 and summary.exit_alerts == 2  # intent, from alerts.csv
    assert summary.alerts_sent == 4 and summary.delivery["delivered"] == 4
    assert daily_report.performance_row(summary)[6] == 4
    text = daily_report.render(summary)
    assert "Alert emails sent:      4" in text and "Not yet delivered" not in text


def test_undelivered_states_are_reported_separately(tmp_path):
    settings = settings_for(tmp_path)
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    outbox = settings.storage.data_path() / "alert_outbox"
    record(outbox, "a", "ENTRY", "PENDING", at("10:25"))
    record(outbox, "b", "EXIT", "SENDING", at("11:00"))
    record(outbox / "unresolved" / DAY.isoformat(), "c", "EXIT", "FAILED", at("12:00"))
    record(outbox, "d", "ENTRY", "WITHDRAWN", at("12:30"))
    record(outbox, "e", "EXIT", "ACKNOWLEDGED", at("13:00"))
    summary = daily_report.build(settings, store)
    assert summary.delivery == {"delivered": 0, "acknowledged": 1, "queued": 1, "uncertain": 1, "failed": 1,
                                "withdrawn": 1, "unknown": 0}
    assert summary.alerts_sent == 0                     # owner acknowledgement does not prove delivery
    assert ("Not yet delivered:      1 acknowledged (delivery unproven), 1 queued, 1 uncertain, 1 failed"
            in daily_report.render(summary))


def test_an_alert_delivered_within_the_wait_window_is_counted_once(tmp_path):
    # Codex release review: strict policy can write delivered=true to the CSV AND a DELIVERED record.
    settings = settings_for(tmp_path)
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    alerts_row(store, "ENTRY", "console,email", "true")
    record(settings.storage.data_path() / "alert_outbox", "x", "ENTRY", "DELIVERED", at("10:25"))
    assert daily_report.build(settings, store).alerts_sent == 1


def test_strict_policy_exit_records_without_kind_are_trade_alerts(tmp_path):
    # Codex release review: strict-policy exits are written without `kind` (Outbox._dispatch).
    settings = settings_for(tmp_path)
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    outbox = settings.storage.data_path() / "alert_outbox"
    record(outbox, "en", "ENTRY", "DELIVERED", at("10:25"),
           "[PAPER][UNDER REVIEW] NIFTY CALL setup - 22800CE @ 10:25")
    record(outbox, "ex", None, "DELIVERED", at("10:52"), "[PAPER] NIFTY CALL exit - TRAILING_STOP @ 10:52")
    record(outbox, "px", None, "FAILED", at("11:10"), "[PAPER] NIFTY CALL exit - TARGET @ 11:10")
    record(outbox, "rx", None, "PENDING", at("11:20"), "[PAPER][RECOVERED] NIFTY  exit - STOP_LOSS @ 11:20")
    record(outbox, "sh", None, "DELIVERED", at("14:10"), "[SHADOW] NIFTY agent warning")
    record(outbox, "ds", None, "DELIVERED", at("15:40"), "[PAPER] NIFTY daily summary")
    record(outbox, "ops", None, "DELIVERED", at("12:00"), "OPS: paper trade NOT opened, disregard")
    summary = daily_report.build(settings, store)
    assert summary.delivery["delivered"] == 2 and summary.delivery["failed"] == 1
    assert summary.delivery["queued"] == 1 and summary.alerts_sent == 2


def test_days_before_the_outbox_still_count_the_csv(tmp_path):
    settings = settings_for(tmp_path)
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    alerts_row(store, "ENTRY", "console,email", "true")
    alerts_row(store, "EXIT", "console,email", "false")
    assert daily_report.build(settings, store).alerts_sent == 1


def test_a_requeued_exit_archived_under_a_later_day_still_counts_on_its_own_day(tmp_path):
    # Codex release review: recovery keeps created_at but archives under carry_day.
    settings = settings_for(tmp_path)
    outbox = settings.storage.data_path() / "alert_outbox"
    record(outbox / "archive" / "2026-10-30", "exit-1", "EXIT", "DELIVERED", at("15:00"))
    record(outbox / "archive" / "2026-10-30", "exit-1b", "EXIT", "DELIVERED", at("10:00", date(2026, 10, 30)))
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    assert daily_report.build(settings, store).delivery["delivered"] == 1
    later = CsvStore(settings, date(2026, 10, 30))
    later.ensure_ready()
    assert daily_report.build(settings, later).delivery["delivered"] == 1        # not double counted


def test_no_outbox_folder_is_safe(tmp_path):
    settings = settings_for(tmp_path)
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    summary = daily_report.build(settings, store)
    assert summary.alerts_sent == 0 and summary.delivery["delivered"] == 0
