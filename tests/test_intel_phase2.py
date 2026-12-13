"""Phase 2 market-intelligence adapters, features and collector safety.

Fixture-based only: every provider response here is hand-written test data fed
through a fake transport. Passing these tests proves the parsing, labelling and
safety logic — it does NOT prove that any live Upstox endpoint behaves this way.
"""

import gzip
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.utils.time_utils import IST
from intel import config as intel_config
from intel.budget import ApiBudget
from intel.collector import MAX_RECORDS_PER_POLL, Collector, build_sources
from intel.config import IntelConfig, IntelConfigError, SourceConfig, parse
from intel.features import build_pre_open, feature_store
from intel.health import trading_health
from intel.sources import blocked, calendar as cal, global_indices as gi, masters, mcx_crude, news_upstox
from intel.store import V1_FIELDS, IntelStore, RecordError, make_record
from intel.upstox_read import GateClosed, ReadError, ReadOnlyClient, env_file_token

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "tok-SECRET-123"


def ist(y, mo, d, h=0, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=IST)


def ms(moment):
    return int(moment.timestamp() * 1000)


class FakeTransport:
    """Returns queued (status, body) responses and remembers every request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers, timeout, limit):
        self.calls.append({"url": url, "headers": dict(headers)})
        status, body = self.responses.pop(0)
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def fake_client(*responses):
    transport = FakeTransport(*responses)
    return ReadOnlyClient(token_provider=lambda: TOKEN, transport=transport), transport


def armed(client):
    client.gate.arm()
    return client


def candles(*rows):
    return {"status": "success", "data": {"candles": [list(r) for r in rows]}}


def quote_payload(key, price, traded, net_change=None, **extra):
    row = {"instrument_token": key, "last_price": price, "last_trade_time": traded,
           "net_change": net_change, "ohlc": {"open": 1, "high": 2, "low": 0.5, "close": 1.5},
           "volume": 10}
    row.update(extra)
    return {"status": "success", "data": {key.replace("|", ":"): row}}


# =================================================================== client

def test_client_refuses_paths_outside_the_read_only_allowlist():
    client, transport = fake_client()
    for path in ("/order/place", "/portfolio/short-term-positions", "/user/profile",
                 "/feed/market-data-feed/authorize"):
        with pytest.raises(PermissionError):
            armed(client).get_json("https://api.upstox.com/v2", path)
    assert transport.calls == []                                  # nothing was sent


def test_one_request_per_reservation():
    client, transport = fake_client((200, quote_payload("A|1", 1, 1)), (200, quote_payload("A|1", 1, 1)))
    with pytest.raises(GateClosed):
        client.quote("A|1")                                       # never armed
    armed(client).quote("A|1")
    with pytest.raises(GateClosed):
        client.quote("A|1")                                       # second request same poll
    assert len(transport.calls) == 1 and client.requests_made == 1


def test_failures_expose_only_a_kind_never_the_token_or_body():
    client, _ = fake_client((401, b'{"error":"token tok-SECRET-123 expired"}'))
    with pytest.raises(ReadError) as caught:
        armed(client).quote("A|1")
    assert caught.value.kind == "HTTP_401_TOKEN" and TOKEN not in str(caught.value)


def test_token_is_read_at_call_time_and_whitespace_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("UPSTOX_ACCESS_TOKEN", raising=False)
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nUPSTOX_ACCESS_TOKEN='abc'\n", encoding="utf-8")
    provider = env_file_token(env)
    assert provider() == "abc"
    env.write_text("UPSTOX_ACCESS_TOKEN=new\n", encoding="utf-8")
    assert provider() == "new"                                    # refreshed token picked up
    env.write_text("UPSTOX_ACCESS_TOKEN=a b\n", encoding="utf-8")
    with pytest.raises(ReadError, match="TOKEN_UNAVAILABLE"):
        provider()
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "fromenv")
    assert provider() == "fromenv"


def test_public_master_download_sends_no_credentials(tmp_path):
    rows = [{"segment": "MCX_FO", "instrument_key": "MCX_FO|1"}]
    client, transport = fake_client((200, gzip.compress(json.dumps(rows).encode())))
    source = masters.InstrumentMasterSource(client, tmp_path, ["MCX"])
    now = ist(2026, 10, 12, 8)
    armed(client)
    record = source.poll(now)[0]
    assert "Authorization" not in transport.calls[0]["headers"]
    loaded, info = masters.load_master(tmp_path, "MCX", now + timedelta(hours=40))
    assert loaded == rows and info["stale"] is True and record["payload"]["rows"] == 1


def test_tampered_master_is_refused(tmp_path):
    masters.save_master(tmp_path, "MCX", gzip.compress(b"[]"), ist(2026, 10, 12), [])
    (tmp_path / "_masters" / "MCX.json.gz").write_bytes(gzip.compress(b"[1]"))
    with pytest.raises(masters.MasterUnavailable, match="CHECKSUM"):
        masters.load_master(tmp_path, "MCX", ist(2026, 10, 12, 1))


# ==================================================================== store

def test_backfill_can_never_claim_availability_or_eligibility():
    now = ist(2026, 10, 12, 12)
    with pytest.raises(RecordError):
        make_record("s", "r", {}, observed_at=now, collected_at=now, available_at=now,
                    collection_mode="BACKFILL")
    with pytest.raises(RecordError):
        make_record("s", "r", {}, observed_at=now, collected_at=now, collection_mode="BACKFILL",
                    pit_eligible=True)
    live = make_record("s", "r", {}, observed_at=now, collected_at=now, available_at=now,
                       collection_mode="LIVE")
    assert live["pit_eligible"] is True
    stale = make_record("s", "r", {}, observed_at=now, collected_at=now, available_at=now,
                        collection_mode="LIVE", status="STALE")
    assert stale["pit_eligible"] is False


def test_schema_v1_records_remain_readable(tmp_path):
    now = ist(2026, 10, 12, 12)
    v2 = make_record("s", "r", {"v": 1}, observed_at=now, collected_at=now)
    v1 = {k: v2[k] for k in V1_FIELDS}
    v1["schema_version"] = 1
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "2026-10-12.jsonl").write_text(json.dumps(v1) + "\n", encoding="utf-8")
    store = IntelStore(tmp_path)
    assert [r["schema_version"] for r in store.read("s")] == [1] and store.corrupt_lines == 0


# ============================================================ global indices

GSPC = gi.CATALOG["GLOBAL_INDEX|^GSPC"]
N225 = gi.CATALOG["GLOBAL_INDEX|^N225"]
GIFT = gi.CATALOG["GLOBAL_INDEX|SGX NIFTY"]


def test_daily_bars_only_for_closed_sessions_and_dst_is_handled():
    now = ist(2026, 11, 3, 9)
    payload = candles(("2026-11-02T00:00:00+05:30", 100, 102, 99, 101, 0),
                      ("2026-10-30T00:00:00+05:30", 99, 101, 98, 100, 0))
    records, _ = gi.daily_records(payload, GSPC, now)
    closes = {r["payload"]["session_date"]: r["payload"]["session_close_at"] for r in records}
    assert closes["2026-11-02"].endswith("-05:00")               # EST after 1 Nov
    assert closes["2026-10-30"].endswith("-04:00")               # EDT before
    assert all(r["source_time"] is None for r in records)        # date-only provider stamp
    # Nikkei's bar for today (closes 15:30 JST = 12:00 IST) is still forming at 09:00 IST.
    forming, _ = gi.daily_records(candles(("2026-11-03T00:00:00+05:30", 1, 2, 0.5, 1.5, 0)), N225, now)
    assert forming == []


def test_late_first_sighting_and_explicit_backfill_are_labelled_backfill():
    now = ist(2026, 10, 12, 9)
    payload = candles(("2026-10-09T00:00:00+05:30", 100, 102, 99, 101, 0),
                      ("2026-10-02T00:00:00+05:30", 99, 101, 98, 100, 0))
    records = {r["payload"]["session_date"]: r for r in gi.daily_records(payload, GSPC, now)[0]}
    fresh, old = records["2026-10-09"], records["2026-10-02"]
    assert fresh["collection_mode"] == "LIVE" and fresh["available_at"] == now.isoformat()
    assert fresh["pit_eligible"] is True
    assert old["collection_mode"] == "BACKFILL" and old["available_at"] is None
    assert old["pit_eligible"] is False and "FIRST_SEEN_LATE" in old["quality_flags"]
    all_backfill, _ = gi.daily_records(payload, GSPC, now, backfill=True)
    assert {r["collection_mode"] for r in all_backfill} == {"BACKFILL"}


def test_invalid_daily_rows_are_rejected():
    now = ist(2026, 10, 12, 9)
    payload = candles(("1980-01-01T00:00:00+05:30", 1, 2, 0.5, 1, 0),      # placeholder date
                      ("2026-10-08T00:00:00", 1, 2, 0.5, 1, 0),             # naive
                      ("2026-10-07T00:00:00+05:30", 1, 0.5, 2, 1, 0),       # high < low
                      ("2026-10-06T00:00:00+05:30", 1, 2, 0.5, 1, 0),       # conflicting dup
                      ("2026-10-06T00:00:00+05:30", 1, 2, 0.5, 1.2, 0),
                      ("2026-10-05T00:00:00+05:30", 1, 2, 0.5, 1, 0))       # valid
    records, rejected = gi.daily_records(payload, GSPC, now)
    # 3 invalid rows + 1 conflicting session (both of its rows dropped, counted once)
    assert [r["payload"]["session_date"] for r in records] == ["2026-10-05"] and rejected == 4


def test_old_quote_is_stale_and_never_presented_as_live():
    now = ist(2026, 10, 12, 8)
    friday = ist(2026, 10, 10, 2, 40)
    record = gi.quote_record(quote_payload(GIFT.key, 25100.0, ms(friday)), GIFT, now, 1200)
    assert record["status"] == "STALE" and "LAST_SESSION_PRICE_NOT_LIVE" in record["quality_flags"]
    assert record["pit_eligible"] is False and record["source_time"] == friday.isoformat()
    bogus = gi.quote_record(quote_payload(GIFT.key, 0, ms(ist(1980, 1, 1))), GIFT, now, 1200)
    assert bogus["status"] == "INVALID" and bogus["source_time"] is None
    assert bogus["payload"]["last_price"] is None                 # never coerced to a number


def test_catalog_mapping_is_checked_and_mismatches_are_not_requested():
    master = [{"instrument_key": "GLOBAL_INDEX|^GSPC", "name": "S&P", "latency": "20 Seconds"},
              {"instrument_key": "GLOBAL_INDEX|^N225", "name": "SOMETHING ELSE"}]
    report = gi.verify_catalog(master)
    assert report["GLOBAL_INDEX|^GSPC"]["state"] == "MASTER_MATCH"
    assert report["GLOBAL_INDEX|^N225"]["state"] == "NAME_MISMATCH"
    assert report["GLOBAL_INDEX|^HSI"]["state"] == "MISSING_FROM_MASTER"
    client, transport = fake_client()
    source = gi.GlobalIndicesSource(client, {"daily": ["GLOBAL_INDEX|^N225"]}, report)
    out = source.poll(ist(2026, 10, 12, 12))
    assert out[0]["status"] == "INVALID" and transport.calls == []


def test_rotation_interleaves_quotes_and_makes_one_request_per_poll():
    now = ist(2026, 10, 12, 8)
    responses = [(200, candles()), (200, quote_payload(GIFT.key, 1.0, ms(now))),
                 (200, candles()), (200, quote_payload(GIFT.key, 1.0, ms(now)))]
    client, transport = fake_client(*responses)
    source = gi.GlobalIndicesSource(client, {"daily": [GSPC.key, N225.key], "quote": [GIFT.key]})
    for _ in range(4):
        armed(client)
        source.poll(now)
    kinds = ["quotes" if "market-quote" in c["url"] else "candle" for c in transport.calls]
    assert kinds == ["candle", "quotes", "candle", "quotes"]
    assert "%5EN225" in transport.calls[2]["url"]


def test_backfill_summary_states_unknown_completeness():
    client, _ = fake_client((200, candles(("2026-09-01T00:00:00+05:30", 1, 2, 0.5, 1, 0))))
    source = gi.GlobalIndicesSource(client, {})
    armed(client)
    # Hong Kong holidays are only verified from 2026-10-01, so September is UNKNOWN.
    records = source.backfill("GLOBAL_INDEX|^HSI", date(2026, 9, 30), date(2026, 9, 1), ist(2026, 10, 12, 12))
    summary = records[-1]["payload"]
    assert summary["completeness"] == "UNKNOWN_HOLIDAYS_NOT_COVERED" and summary["bars"] == 1
    assert summary["expected_sessions"] is None
    assert all(not r["pit_eligible"] for r in records)


# ====================================================================== MCX

def crude_row(key, underlying, expiry, kind="FUT"):
    return {"segment": "MCX_FO", "instrument_type": kind, "underlying_symbol": underlying,
            "instrument_key": key, "trading_symbol": f"{underlying} {kind} {expiry:%d %b %y}".upper(),
            "expiry": ms(expiry), "lot_size": 100 if underlying == "CRUDEOIL" else 10,
            "price_quote_unit": "BBL", "underlying_key": "MCX_COM|294"}


OCT = ist(2026, 10, 19, 23, 59)
NOV = ist(2026, 11, 19, 23, 59)
MASTER = [crude_row("MCX_FO|OCT", "CRUDEOIL", OCT), crude_row("MCX_FO|NOV", "CRUDEOIL", NOV),
          crude_row("MCX_FO|MINI", "CRUDEOILM", ist(2026, 10, 16, 23, 59)),
          crude_row("MCX_FO|OPT", "CRUDEOIL", ist(2026, 10, 14, 23, 59), kind="CE")]


def test_front_month_policy_is_dynamic_and_excludes_mini_and_options():
    assert mcx_crude.select_front_month(MASTER, ist(2026, 10, 12))["instrument_key"] == "MCX_FO|OCT"
    # Within 72 hours of the October expiry the policy moves to November.
    assert mcx_crude.select_front_month(MASTER, ist(2026, 10, 17, 12))["instrument_key"] == "MCX_FO|NOV"
    with pytest.raises(mcx_crude.ContractSelectionError, match="AMBIGUOUS"):
        mcx_crude.select_front_month(MASTER + [crude_row("MCX_FO|DUP", "CRUDEOIL", OCT)], ist(2026, 10, 12))
    with pytest.raises(mcx_crude.ContractSelectionError, match="NO_ELIGIBLE"):
        mcx_crude.select_front_month(MASTER, ist(2026, 12, 1))


def test_rollover_is_recorded_and_contracts_are_never_stitched(tmp_path):
    store = IntelStore(tmp_path)
    loader = lambda now: (MASTER, {"sha256": "abc", "fetched_at": now.isoformat(), "stale": False})
    t1, t2 = ist(2026, 10, 15, 12), ist(2026, 10, 17, 12)
    client, _ = fake_client((200, quote_payload("MCX_FO|OCT", 8890, ms(t1))),
                            (200, quote_payload("MCX_FO|NOV", 8950, ms(t2))))
    source = mcx_crude.McxCrudeSource(client, loader, store=store)
    for now in (t1, t2):
        armed(client)
        for r in source.poll(now):
            store.append(r, now=now)
    rows = list(store.read("mcx_crude"))
    quotes = [r for r in rows if "|Q|" in r["record_id"]]
    assert [q["payload"]["contract"]["instrument_key"] for q in quotes] == ["MCX_FO|OCT", "MCX_FO|NOV"]
    rollovers = [r for r in rows if r["record_id"].startswith("rollover|")]
    assert len(rollovers) == 1 and rollovers[0]["payload"]["to"]["instrument_key"] == "MCX_FO|NOV"


def test_failed_quote_does_not_advance_the_contract_selection(tmp_path):
    loader = lambda now: (MASTER, {"sha256": "abc", "fetched_at": now.isoformat(), "stale": False})
    t1, t2, t3 = ist(2026, 10, 15, 12), ist(2026, 10, 17, 12), ist(2026, 10, 17, 13)
    client, _ = fake_client((200, quote_payload("MCX_FO|OCT", 8890, ms(t1))), (500, b""),
                            (200, quote_payload("MCX_FO|NOV", 8950, ms(t3))))
    source = mcx_crude.McxCrudeSource(client, loader)
    armed(client); source.poll(t1)
    armed(client)
    with pytest.raises(ReadError):
        source.poll(t2)
    armed(client)
    assert any(r["record_id"].startswith("rollover|") for r in source.poll(t3))


def test_a_brent_or_other_row_is_never_accepted_as_mcx_crude():
    now = ist(2026, 10, 12, 12)
    client, _ = fake_client((200, quote_payload("GLOBAL_INDICATOR|BZUSD", 80.0, ms(now))))
    source = mcx_crude.McxCrudeSource(client, lambda n: (MASTER, {"stale": False}))
    armed(client)
    with pytest.raises(ValueError, match="quote row"):
        source.poll(now)


# ===================================================================== news

UNIVERSE = [{"symbol": "AAA", "isin": "INE000A00001", "instrument_key": "NSE_EQ|INE000A00001"},
            {"symbol": "BBB", "isin": "INE000B00001", "instrument_key": "NSE_EQ|INE000B00001"}]
KA, KB = UNIVERSE[0]["instrument_key"], UNIVERSE[1]["instrument_key"]


def article(heading, published, link="https://news.example.com/a?utm=1", summary="s"):
    return {"heading": heading, "summary": summary, "article_link": link, "published_time": ms(published)}


def news_payload(**by_key):
    return {"status": "success", "data": by_key, "metadata": {"page": {"total_pages": 1}}}


def test_news_parts_are_separated_and_invalid_rows_excluded():
    now = ist(2026, 10, 12, 9)
    payload = news_payload(**{KA: [article("Big order", now - timedelta(hours=1)),
                                   article("From the future", now + timedelta(hours=1), "https://x.com/f"),
                                   article("Plain http", now - timedelta(hours=1), "http://x.com/h"),
                                   article("", now - timedelta(hours=1), "https://x.com/e")]})
    articles, mapping, counts, excluded = news_upstox.normalize_rows(payload, [KA], now)
    assert excluded == 3 and counts[KA] == 1
    (body,) = articles.values()
    assert set(body) == {"A_headline", "B_metadata", "C_interpretation"}
    assert body["C_interpretation"] is None
    assert body["B_metadata"]["article_link"] == "https://news.example.com/a"   # tracking stripped


def test_same_story_for_two_companies_is_one_article_and_two_mappings(tmp_path):
    now = ist(2026, 10, 12, 9)
    story = article("Sector news", now - timedelta(hours=2))
    client, _ = fake_client((200, news_payload(**{KA: [story], KB: [story]})),
                            (200, news_payload(**{KA: [dict(story, heading="Sector news (updated)")]})))
    source = news_upstox.NewsUpstoxSource(client, UNIVERSE, {"batch_size": 2})
    store = IntelStore(tmp_path)
    for moment in (now, now + timedelta(minutes=20)):
        armed(client)
        for r in source.poll(moment):
            store.append(r, now=moment)
    articles = list(store.read("news_upstox"))
    assert len({a["record_id"] for a in articles}) == 1
    assert len(articles) == 2                                     # the heading change is a revision
    assert len(list(store.read("news_upstox_map"))) == 2
    first = articles[0]
    assert first["source_time"] != first["available_at"] and first["collection_mode"] == "LIVE"


def test_news_batches_rotate_over_the_whole_universe():
    companies = [{"symbol": f"S{i}", "isin": f"INE{i:09d}", "instrument_key": f"NSE_EQ|INE{i:09d}"}
                 for i in range(7)]
    source = news_upstox.NewsUpstoxSource(fake_client()[0], companies, {"batch_size": 3})
    seen = set()
    for _ in range(3):
        seen.update(source.next_batch())
    assert len(seen) == 7
    with pytest.raises(ValueError):
        news_upstox.NewsUpstoxSource(fake_client()[0], companies, {"batch_size": 31})


def test_shipped_universe_is_valid_and_excludes_the_suzlon_key():
    companies = news_upstox.load_universe(ROOT / "intel" / "news_universe.json")
    keys = {c["instrument_key"] for c in companies}
    assert "NSE_EQ|INE040A01034" in keys                          # HDFC Bank
    assert "NSE_EQ|INE040H01021" not in keys                      # Suzlon (engine config bug)


def test_universe_is_checked_against_the_master(tmp_path):
    master = [{"segment": "NSE_EQ", "instrument_key": KA, "trading_symbol": "AAA"},
              {"segment": "NSE_EQ", "instrument_key": KB, "trading_symbol": "WRONG"}]
    path = tmp_path / "universe.json"
    path.write_text(json.dumps({"justification": "test", "companies": UNIVERSE}), encoding="utf-8")
    with pytest.raises(news_upstox.UniverseError, match="BBB"):
        news_upstox.load_universe(path, master)


# ================================================================= calendar

HEADER = ",".join(cal.REQUIRED + ("change_note", "supersedes"))


def calendar_file(tmp_path, *rows):
    path = tmp_path / "cal.csv"
    path.write_text(HEADER + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


def cal_row(event_id, status="CONFIRMED", time="16:00", time_status="CONVENTIONAL_UNVERIFIED",
            day="2026-10-12", note="", supersedes=""):
    return (f"{event_id},IN_CPI,IN,CPI,{day},{time},Asia/Kolkata,{time_status},{status},MoSPI,"
            f"https://mospi.gov.in/x,2026-10-10,me,,{note},{supersedes}")


def test_calendar_lifecycle_and_certainty_are_explicit(tmp_path):
    path = calendar_file(tmp_path, cal_row("A"), cal_row("B", "RESCHEDULED", note="moved by MoSPI",
                                                          supersedes="A"),
                         cal_row("C", "CANCELLED", note="withdrawn"))
    events = cal.load_events(path)
    assert cal.certainty(events[0]) == {"date": "VERIFIED", "time": "CONVENTIONAL_UNVERIFIED",
                                        "lifecycle": "SCHEDULED"}
    assert cal.certainty(events[1])["lifecycle"] == "RESCHEDULED"
    upcoming = cal.upcoming(events, ist(2026, 10, 12, 9), 24)
    assert {e["event_id"] for e in upcoming} == {"A", "B"}        # cancelled excluded
    record = next(r for r in cal.CalendarSource(path).poll(ist(2026, 10, 10)) if r["record_id"] == "A")
    assert "TIME_CONVENTIONAL_NOT_CONFIRMED" in record["quality_flags"]
    assert record["payload"]["time_status"] == "CONVENTIONAL_UNVERIFIED"   # never upgraded


@pytest.mark.parametrize("row,message", [
    (cal_row("X", "RESCHEDULED"), "change_note"),
    (cal_row("X", "CANCELLED"), "change_note"),
    (cal_row("X", supersedes="X"), "itself"),
    (cal_row("X", supersedes="NOPE"), "unknown event"),
])
def test_calendar_change_rules(tmp_path, row, message):
    with pytest.raises(cal.CalendarError, match=message):
        cal.load_events(calendar_file(tmp_path, row))


def test_calendar_changes_are_appended_as_revisions(tmp_path):
    store = IntelStore(tmp_path / "s")
    path = calendar_file(tmp_path, cal_row("A"))
    for r in cal.CalendarSource(path).poll(ist(2026, 10, 10)):
        store.append(r, now=ist(2026, 10, 10))
    path = calendar_file(tmp_path, cal_row("A", "RESCHEDULED", day="2026-10-13", note="moved"))
    for r in cal.CalendarSource(path).poll(ist(2026, 10, 11)):
        store.append(r, now=ist(2026, 10, 11))
    revs = store.revisions("calendar", "A")
    assert [r["payload"]["scheduled_date"] for r in revs] == ["2026-10-12", "2026-10-13"]


def test_maintenance_report_finds_monthly_gaps(tmp_path):
    events = cal.load_events(calendar_file(tmp_path, cal_row("A", day="2026-10-12")))
    report = cal.maintenance_report(events, date(2026, 10, 10))
    assert "IN_CPI 2026-11" in report["monthly_gaps"] and "IN_CPI 2026-10" not in report["monthly_gaps"]
    assert "A" in report["conventional_time_within_14_days"]
    shipped = cal.maintenance_report(cal.load_events(ROOT / "intel" / "calendar_events.csv"), date(2026, 10, 10))
    assert shipped["monthly_gaps"] == []                          # Phase 3 filled Oct US / Dec India


# ================================================================== blocked

@pytest.mark.parametrize("name", sorted(blocked.BLOCKED))
def test_blocked_sources_cannot_be_enabled(tmp_path, name):
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={
        name: SourceConfig(name=name, enabled=True, network=True, max_calls_per_day=1)})
    with pytest.raises(blocked.BlockedSourceError):
        build_sources(cfg)


# ================================================================== health

def write_status(path, moment, **fields):
    document = {"timestamp": moment.isoformat(), "running": True, "feed": "CONNECTED",
                "storage_healthy": True}
    document.update(fields)
    path.write_text(json.dumps(document), encoding="utf-8")


def test_trading_health_states(tmp_path):
    now = ist(2026, 10, 12, 11)
    path = tmp_path / "runtime_status.json"
    assert trading_health(path, now)[0] == "NOT_RUNNING"
    write_status(path, now)
    assert trading_health(path, now)[0] == "HEALTHY"
    write_status(path, now, storage_healthy=False)
    assert trading_health(path, now)[0] == "UNHEALTHY"
    write_status(path, now, feed="RECONNECTING")
    assert trading_health(path, now)[0] == "UNHEALTHY"
    write_status(path, now - timedelta(hours=1), storage_healthy=False)
    assert trading_health(path, now)[0] == "NOT_RUNNING"          # stale heartbeat
    path.write_text("{torn", encoding="utf-8")
    assert trading_health(path, now)[0] == "UNKNOWN"


# ================================================================ collector

def network_collector(tmp_path, responses, clock, status_file=None, **cfg_kw):
    client, transport = fake_client(*responses)
    source_cfg = SourceConfig(name="global_indices", enabled=True, network=True, interval_seconds=10,
                              max_calls_per_day=50, min_call_spacing_seconds=1,
                              options={"quote": [GIFT.key]})
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={"global_indices": source_cfg},
                      trading_status_file=status_file, **cfg_kw)
    sources = build_sources(cfg, client_factory=lambda name: client, clock=clock)
    return Collector(cfg, sources, clock=clock, sleeper=lambda s: None), transport


def budget_calls(tmp_path, name="global_indices"):
    path = tmp_path / "_budget" / f"{name}.json"
    return json.loads(path.read_text())["calls"] if path.exists() else 0


def test_no_network_request_in_the_wider_pause_window(tmp_path):
    now = [ist(2026, 10, 12, 9, 26)]
    collector, transport = network_collector(
        tmp_path, [(200, quote_payload(GIFT.key, 1.0, ms(ist(2026, 10, 12, 9, 35))))], lambda: now[0])
    collector.run_once()
    assert transport.calls == [] and budget_calls(tmp_path) == 0
    now[0] = ist(2026, 10, 12, 9, 35, 1)
    collector.run_once()
    assert len(transport.calls) == 1 and budget_calls(tmp_path) == 1


def test_network_polling_pauses_while_trading_is_unhealthy(tmp_path):
    now = ist(2026, 10, 12, 11)
    status = tmp_path / "runtime_status.json"
    write_status(status, now, storage_healthy=False)
    collector, transport = network_collector(
        tmp_path / "d", [(200, quote_payload(GIFT.key, 1.0, ms(now)))], lambda: now, status)
    collector.run_once()
    assert transport.calls == [] and collector.stats["skipped_health"] == 1
    assert budget_calls(tmp_path / "d") == 0
    write_status(status, now)
    collector.run_once()
    assert len(transport.calls) == 1


def test_budget_on_disk_equals_requests_made_including_failures(tmp_path):
    now = [ist(2026, 10, 12, 11)]
    responses = [(200, quote_payload(GIFT.key, 1.0, ms(now[0]))), (429, b""), (500, b"")]
    collector, transport = network_collector(tmp_path, responses, lambda: now[0])
    for step in range(3):
        now[0] = ist(2026, 10, 12, 11) + timedelta(hours=step)
        collector.run_once()
    assert len(transport.calls) == budget_calls(tmp_path) == 3
    failures = [r for r in IntelStore(tmp_path).read("global_indices") if r["status"] == "UNAVAILABLE"]
    assert [f["payload"]["error_kind"] for f in failures] == ["HTTP_429_RATE_LIMIT", "HTTP_5XX"]
    assert TOKEN not in (tmp_path / "global_indices" / "2026-10-12.jsonl").read_text()


def test_failures_back_off_exponentially(tmp_path):
    now = [ist(2026, 10, 12, 11)]
    collector, transport = network_collector(tmp_path, [(500, b""), (500, b"")], lambda: now[0])
    collector.run_once()
    first = collector.next_due["global_indices"] - now[0]
    now[0] += timedelta(seconds=5)                       # before the backoff expires
    collector.run_once()
    assert len(transport.calls) == 1                     # not retried early
    now[0] = collector.next_due["global_indices"]
    collector.run_once()
    second = collector.next_due["global_indices"] - now[0]
    assert first == timedelta(seconds=20) and second == timedelta(seconds=40)


def test_records_per_poll_are_bounded(tmp_path):
    class Flood:
        name, network = "flood", False

        def poll(self, now):
            return [make_record("flood", f"r{i}", {"i": i}, observed_at=now, collected_at=now)
                    for i in range(MAX_RECORDS_PER_POLL + 25)]
    cfg = IntelConfig(enabled=True, data_dir=tmp_path,
                      sources={"flood": SourceConfig(name="flood", enabled=True)})
    collector = Collector(cfg, [Flood()], clock=lambda: ist(2026, 10, 12, 11), sleeper=lambda s: None)
    collector.run_once()
    assert collector.stats["written"] == MAX_RECORDS_PER_POLL and collector.stats["truncated"] == 25


def test_local_network_failures_back_off_at_most_15_minutes_and_a_resume_repolls(tmp_path):
    """17 Oct: failures right after two Windows resumes pushed sources 5 h out."""
    from intel.collector import NETWORK_BACKOFF_MAX, RESUME_GRACE

    class Offline(Exception):
        kind = "NETWORK"

    class Down:
        name, network, kind = "down", False, Offline

        def poll(self, now):
            raise self.kind()
    now = [ist(2026, 10, 17, 18, 8)]
    cfg = IntelConfig(enabled=True, data_dir=tmp_path,
                      sources={"down": SourceConfig(name="down", enabled=True, interval_seconds=300)})
    collector = Collector(cfg, [Down()], clock=lambda: now[0], sleeper=lambda s: None)
    for _ in range(6):
        collector.run_once()
        now[0] = collector.next_due["down"]
    collector.run_once()                                                         # 7th consecutive failure
    assert collector.next_due["down"] - now[0] == NETWORK_BACKOFF_MAX          # capped, not 5 h

    class Remote:
        name, network = "remote", True
    remote = Remote()
    collector.sources.append(remote)
    collector.failures["remote"] = 6
    collector.next_due["remote"] = now[0] + timedelta(hours=5)
    collector.on_resume(now[0], 9000)
    assert collector.failures["remote"] == 6  # A12: resume is not proof of recovery
    assert collector.next_due["remote"] == now[0] + RESUME_GRACE and collector.stats["resumes"] == 1


class Labeller:
    """A labelling source with a pending backlog; one batch per poll."""
    name, network = "labeller", True

    def __init__(self, pending, fail=False):
        self.pending, self.fail, self.calls = pending, fail, 0

    def has_pending(self, now):
        return self.pending > 0

    def poll(self, now):
        self.calls += 1
        if self.fail:
            raise RuntimeError("down")
        self.pending -= 1
        return []


def catch_up_collector(tmp_path, now, source, max_calls=3):
    from intel.config import CatchUp
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={"labeller": SourceConfig(
        name="labeller", enabled=True, network=True, interval_seconds=600, max_calls_per_day=1,
        min_call_spacing_seconds=60,
        catch_up=CatchUp(datetime.strptime("08:15", "%H:%M").time(),
                         datetime.strptime("08:55", "%H:%M").time(), max_calls, 10.0))})
    return Collector(cfg, [source], clock=lambda: now[0], sleeper=lambda s: None)


def test_catch_up_drains_the_backlog_before_the_brief_under_its_own_budget(tmp_path):
    """18 Oct: the daily caps ran out by 18:08 and 1,730 headlines waited unlabelled."""
    now = [ist(2026, 10, 19, 8, 15)]                       # Monday
    source = Labeller(pending=10)
    collector = catch_up_collector(tmp_path, now, source)
    ApiBudget(tmp_path / "_budget" / "labeller.json", 1, 60).reserve(ist(2026, 10, 19, 1))  # daily cap spent
    for _ in range(6):
        collector.run_once()
        now[0] += timedelta(seconds=15)                    # one collector cycle
    assert source.calls == 3                               # every cycle until the catch-up cap
    saved = json.loads((tmp_path / "_budget" / "labeller_catchup.json").read_text())
    assert saved["calls"] == 3


def test_catch_up_is_weekday_only_window_bound_and_respects_backoff(tmp_path):
    now = [ist(2026, 10, 18, 8, 20)]                       # Sunday: normal schedule
    source = Labeller(pending=10)
    collector = catch_up_collector(tmp_path, now, source)
    for _ in range(3):
        collector.run_once()
        now[0] += timedelta(seconds=15)
    assert source.calls == 1
    now[0] = ist(2026, 10, 19, 8, 55)                      # window end is exclusive
    assert collector._catch_up_budget(source, now[0]) is None
    failing = Labeller(pending=10, fail=True)
    now[0] = ist(2026, 10, 19, 8, 30)
    collector = catch_up_collector(tmp_path / "b", now, failing)
    for _ in range(4):
        collector.run_once()
        now[0] += timedelta(seconds=15)
    assert failing.calls == 1                              # a failure backs off, even in catch-up


def test_catch_up_config_is_validated():
    base = {"enabled": True, "network": True, "max_calls_per_day": 5}
    ok = parse({"sources": {"s": dict(base, catch_up={"start": "08:15", "end": "08:55", "max_calls": 50})}})
    assert ok.sources["s"].catch_up.max_calls == 50
    for bad in ({"start": "08:15", "end": "09:30", "max_calls": 5},          # overlaps the 09:25 pause
                {"start": "08:55", "end": "08:15", "max_calls": 5},
                {"start": "08:15", "end": "08:55"},
                {"start": "08:15", "end": "08:55", "max_calls": 5, "min_call_spacing_seconds": 1}):
        with pytest.raises(IntelConfigError):
            parse({"sources": {"s": dict(base, catch_up=bad)}})
    with pytest.raises(IntelConfigError, match="network"):
        parse({"sources": {"s": {"enabled": True, "catch_up": {"start": "08:15", "end": "08:55", "max_calls": 5}}}})


def test_shipped_news_config_catches_up_both_labellers_before_the_brief():
    cfg = intel_config.load_config(ROOT / "intel" / "intel_config_news.json")
    for name in ("market_news", "news_sentiment"):
        window = cfg.sources[name].catch_up
        assert window.end <= datetime.strptime("09:00", "%H:%M").time() and window.max_calls <= 200


# ================================================================== config

def test_shipped_config_keeps_every_network_source_disabled():
    cfg = intel_config.load_config()
    assert cfg.enabled is False
    for name in ("instrument_masters", "global_indices", "mcx_crude", "news_upstox"):
        source = cfg.sources[name]
        assert source.network and not source.enabled and source.max_calls_per_day > 0
        assert source.min_call_spacing_seconds >= 60
    assert [s.name for s in build_sources(cfg)] == ["calendar"]
    assert cfg.in_network_pause(ist(2026, 10, 12, 9, 25)) and not cfg.in_network_pause(ist(2026, 10, 12, 9, 36))
    assert cfg.trading_status_file.name == "runtime_status.json"


def test_network_pause_must_contain_the_quiet_window():
    with pytest.raises(IntelConfigError, match="contain"):
        parse({"network_pause_window": {"start": "09:30:00", "end": "09:40:00"}})


def test_unknown_network_source_or_undeclared_network_is_refused(tmp_path):
    for sources in ({"mystery": SourceConfig(name="mystery", enabled=True)},
                    {"global_indices": SourceConfig(name="global_indices", enabled=True)}):
        with pytest.raises(ValueError):
            build_sources(IntelConfig(enabled=True, data_dir=tmp_path, sources=sources))


# ================================================================= features

DECISION = ist(2026, 10, 12, 9, 10)


def populated_store(tmp_path):
    store = IntelStore(tmp_path)

    def put(records, moment):
        for r in records:
            store.append(r, now=moment)
    seen = ist(2026, 10, 10, 8)
    put(gi.daily_records(candles(("2026-10-08T00:00:00+05:30", 100, 101, 99, 100, 0),
                                 ("2026-10-09T00:00:00+05:30", 100, 102, 99, 101, 0)), GSPC, seen)[0], seen)
    put(gi.daily_records(candles(("2026-10-08T00:00:00+05:30", 200, 201, 199, 200, 0),
                                 ("2026-10-09T00:00:00+05:30", 200, 201, 197, 198, 0)), N225, seen)[0], seen)
    hsi = gi.CATALOG["GLOBAL_INDEX|^HSI"]
    put(gi.daily_records(candles(("2026-10-08T00:00:00+05:30", 1, 2, 0.5, 1, 0),
                                 ("2026-10-09T00:00:00+05:30", 1, 2, 0.5, 1.1, 0)), hsi, seen,
                         backfill=True)[0], seen)
    for traded, observed, price in ((ist(2026, 10, 9, 15, 29), ist(2026, 10, 9, 15, 30), 25000.0),
                                    (ist(2026, 10, 12, 9, 5), ist(2026, 10, 12, 9, 6), 25100.0),
                                    (ist(2026, 10, 12, 9, 9, 20), ist(2026, 10, 12, 9, 9, 30), 26000.0)):
        put([gi.quote_record(quote_payload(GIFT.key, price, ms(traded)), GIFT, observed, 1200)], observed)
    loader = lambda now: (MASTER, {"sha256": "abc", "fetched_at": now.isoformat(), "stale": False})
    t = ist(2026, 10, 12, 9)
    client, _ = fake_client((200, quote_payload("MCX_FO|OCT", 8890.0, ms(t), net_change=-110.0)),
                            (200, news_payload(**{KA: [article("Order win", t - timedelta(hours=3))],
                                                  KB: []})))
    armed(client)
    put(mcx_crude.McxCrudeSource(client, loader).poll(t), t)
    armed(client)
    put(news_upstox.NewsUpstoxSource(client, UNIVERSE, {"batch_size": 2}).poll(t), t)
    path = calendar_file(tmp_path, cal_row("IN_CPI_X"))
    put(cal.CalendarSource(path).poll(ist(2026, 10, 10)), ist(2026, 10, 10))
    return store


def test_features_are_strictly_point_in_time(tmp_path):
    store = populated_store(tmp_path / "obs")
    record = build_pre_open(store, DECISION, now=ist(2026, 10, 12, 9, 12))
    f = record["payload"]["features"]
    assert f["us_GSPC"]["value"] == 1.0
    assert f["asia_N225"]["value"] == -1.0
    assert f["asia_HSI"]["missing_reason"] == "FEWER_THAN_TWO_ELIGIBLE_COMPLETED_SESSIONS"  # backfill only
    assert f["gift_overnight"]["value"] == 0.4                    # 09:09:30 quote is after the cutoff
    assert f["mcx_crude"]["value"] == round(-110 / 9000 * 100, 4)
    assert f["mcx_crude"]["contract"] == "MCX_FO|OCT"
    assert f["disagreement"]["value"] is True
    assert f["events_next_72h"]["value"][0]["event_id"] == "IN_CPI_X"
    assert f["news_24h"]["value"]["articles_observed_24h"] == 1
    assert f["news_24h"]["coverage"]["complete"] is True
    assert record["collection_mode"] == "DERIVED" and "asia_HSI" in record["payload"]["missing"]
    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for v in node:
                yield from keys(v)
    assert not [k for k in keys(record["payload"]) if "score" in k.lower() or "signal" in k.lower()]


def test_features_do_not_change_when_later_data_arrives(tmp_path):
    store = populated_store(tmp_path / "obs")
    before = build_pre_open(store, DECISION, now=ist(2026, 10, 12, 9, 12))["payload"]
    late = ist(2026, 10, 12, 9, 20)
    store.append(gi.quote_record(quote_payload(GIFT.key, 27000.0, ms(late)), GIFT, late, 1200), now=late)
    after = build_pre_open(IntelStore(tmp_path / "obs"), DECISION, now=ist(2026, 10, 12, 10))["payload"]
    assert before == after


def test_features_are_stored_apart_from_observations(tmp_path):
    store = populated_store(tmp_path)
    record = build_pre_open(store, DECISION, now=ist(2026, 10, 12, 9, 12))
    assert feature_store(tmp_path).append(record, now=ist(2026, 10, 12, 9, 12))
    assert (tmp_path / "features" / "pre_open").is_dir()
    assert not (tmp_path / "pre_open").exists()


# ================================================================== script

def load_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("intel_session", ROOT / "scripts" / "intel_session.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backfill_is_refused_while_disabled(capsys):
    assert load_script().main(["--backfill", GSPC.key, "--from", "2026-01-01", "--to", "2026-10-09"]) == 3
    assert "disabled" in capsys.readouterr().err


def test_local_helpers_run_without_network(tmp_path, capsys):
    module = load_script()
    assert module.main(["--calendar-report"]) == 0
    assert "monthly_gaps" in capsys.readouterr().out
    assert module.main(["--dry-run", str(tmp_path), "--features", "2026-10-12T09:10+05:30"]) == 0
    assert (tmp_path / "features" / "pre_open").is_dir()


def test_a_renewed_token_repolls_auth_failed_sources_at_once(tmp_path):
    """A 401 backs off up to 6 h; the owner's morning renewal must not wait for it."""
    import os

    class Refused(Exception):
        kind = "HTTP_401_TOKEN"

    class Upstox:
        name, network = "upstox_src", False
        calls = 0

        def poll(self, now):
            Upstox.calls += 1
            if Upstox.calls == 1:
                raise Refused()
            return []
    env = tmp_path / ".env"
    env.write_text("X=1", encoding="utf-8")
    now = [ist(2026, 10, 21, 4, 0)]
    cfg = IntelConfig(enabled=True, data_dir=tmp_path / "intel", credentials_env_file=env,
                      sources={"upstox_src": SourceConfig(name="upstox_src", enabled=True, interval_seconds=300)})
    collector = Collector(cfg, [Upstox()], clock=lambda: now[0], sleeper=lambda s: None)
    collector.run_once()
    assert collector.source_status["upstox_src"]["reason"] == "HTTP_401_TOKEN"
    assert collector.next_due["upstox_src"] - now[0] >= timedelta(minutes=10)
    now[0] += timedelta(minutes=1)
    collector.run_once()
    assert Upstox.calls == 1                               # still backing off, file unchanged
    os.utime(env, (env.stat().st_atime, env.stat().st_mtime + 5))      # owner renewed the token
    collector.run_once()
    assert Upstox.calls == 2 and collector.source_status["upstox_src"]["state"] == "OK"
    assert "upstox_src" not in collector.failures
    assert collector.credentials_changed(now[0]) is False  # no further change: nothing to do

def test_global_daily_probe_is_isolated_disabled_and_bounded():
    """Item 4 (2026-10-21): the one-off daily-bar probe can never write into the live store."""
    probe = intel_config.load_config(ROOT / "intel" / "probes" / "global_daily_probe.json")
    live = intel_config.load_config(ROOT / "intel" / "intel_config_news.json")
    assert probe.enabled is False and probe.data_dir != live.data_dir
    assert "intel_probe" in str(probe.data_dir)
    assert set(probe.sources) == {"global_indices"} and probe.sources["global_indices"].max_calls_per_day <= 8
    assert live.sources["global_indices"].options["daily"] == []          # continuous daily collection stays off
