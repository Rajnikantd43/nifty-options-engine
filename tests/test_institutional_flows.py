"""FII/DII activity records: point-in-time rules, backfill isolation, schema checks. No network."""

from datetime import datetime, timedelta

import pytest

from app.utils.time_utils import IST
from intel.collector import NETWORK_SOURCES
from intel.sources import institutional as inst
from intel.store import IntelStore
from intel.upstox_read import ALLOWED, API_V2

NOW = datetime(2026, 10, 14, 8, 0, tzinfo=IST)


def stamp(y, m, d):
    return int(datetime(y, m, d, tzinfo=IST).timestamp() * 1000)


def payload(*days, segment="NSE_EQ|CASH"):
    return {"status": "success", "data": {segment: [
        {"time_stamp": stamp(*d), "buy_amount": 100.0, "sell_amount": 140.0, "buy_contracts": 0,
         "sell_contracts": 0, "oi_contracts": 0, "oi_amount": 0.0, "total_long_contracts": 0,
         "total_short_contracts": 0, "total_call_long_contracts": 0, "total_put_long_contracts": 0,
         "total_call_short_contracts": 0, "total_put_short_contracts": 0} for d in days]}}


def test_recent_session_is_live_and_older_is_backfill():
    rows = inst.records(payload((2026, 10, 13), (2026, 10, 1)), "fii", NOW)
    by_day = {r["payload"]["session_date"]: r for r in rows}
    recent, old = by_day["2026-10-13"], by_day["2026-10-01"]
    assert recent["collection_mode"] == "LIVE" and recent["available_at"] == NOW.isoformat()
    assert old["collection_mode"] == "BACKFILL" and old["available_at"] is None and not old["pit_eligible"]
    assert recent["payload"]["net_amount"] == -40.0 and recent["payload"]["kind"] == "FII"
    assert recent["record_id"] == "FII|NSE_EQ|CASH|2026-10-13"


def test_future_rows_are_dropped_and_bad_rows_raise():
    assert inst.records(payload((2026, 10, 15)), "dii", NOW) == []
    bad = payload((2026, 10, 13))
    bad["data"]["NSE_EQ|CASH"][0]["buy_amount"] = "lots"
    with pytest.raises(inst.InstitutionalSchemaError):
        inst.records(bad, "fii", NOW)
    with pytest.raises(inst.InstitutionalSchemaError):
        inst.records({"status": "success", "data": {}}, "fii", NOW)


class FakeClient:
    class Gate:
        def arm(self):
            pass

    def __init__(self):
        self.gate, self.calls = self.Gate(), []

    def institutional(self, kind, from_day=None):
        self.calls.append((kind, from_day))
        return payload((2026, 10, 13), (2026, 10, 9), (2026, 9, 30))


def test_backfill_leaves_sessions_inside_the_live_window_to_the_collector(tmp_path):
    store = IntelStore(tmp_path)
    client = FakeClient()
    written, requests = inst.backfill(client, store, start=datetime(2026, 10, 1).date(),
                                      end=datetime(2026, 10, 13).date(), now=NOW, step_days=35)
    days = sorted(r["payload"]["session_date"] for r in store.read(inst.NAME))
    assert days == ["2026-10-09", "2026-10-09"]        # FII and DII copies; 13 Oct left for LIVE, 30 Sep before start
    assert all(r["collection_mode"] == "BACKFILL" for r in store.read(inst.NAME))
    assert requests == len(client.calls) == 2 * 2


def test_source_is_registered_and_its_paths_are_allowlisted():
    assert "institutional_flows" in NETWORK_SOURCES
    assert (API_V2, "/market/fii") in ALLOWED and (API_V2, "/market/dii") in ALLOWED
