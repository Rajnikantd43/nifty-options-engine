"""Phase 3 live read validation: at most SEVEN read-only Upstox requests, ever.

Owner-approved plan (2026-10-10). Runs in the foreground only, never scheduled.

    python scripts/intel_validate_live.py --plan                 show steps + preconditions, no request
    python scripts/intel_validate_live.py --confirm --steps 3,4  run selected steps now

Before EACH request it checks, and refuses on failure:
  * outside 09:25-09:35 IST (and the 09:29:30-09:31:00 quiet window);
  * trading-session heartbeat not UNHEALTHY/UNKNOWN (cancel rather than compete);
  * the lifetime validation counter (<data_dir>/_budget/live_validation.json) is
    below 7 — reserved on disk BEFORE the request;
  * the step has not already succeeded;
  * the instrument identity is confirmed from the STORED Upstox master;
  * the venue is in session where the step needs it (USD/INR, MCX, GIFT, Asia);
  * the path is on the GET-only allowlist (orders are structurally impossible).
Writes <data_dir>/validation/live_<timestamp>.json: response shapes (keys/types,
no values beyond the parsed fields listed), timestamps, freshness and whether the
adapter accepted the data. The access token is never printed or stored.
"""

import argparse
import json
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.utils.time_utils import IST  # noqa: E402
from intel import sessions  # noqa: E402
from intel.config import load_config  # noqa: E402
from intel.health import PAUSE_STATES, trading_health  # noqa: E402
from intel.schema_check import SchemaMismatch, check_candles, check_news, describe  # noqa: E402
from intel.sources import global_indices as gi, masters, mcx_crude, news_upstox  # noqa: E402
from intel.sources.common import epoch_ms, quote_row  # noqa: E402
from intel.upstox_read import ReadError, ReadOnlyClient, env_file_token  # noqa: E402

LIFETIME_CAP = 7
# Owner-approved extra requests beyond the cap, each tied to ONE step.
# 2026-10-12 ~10:10 IST: owner approved one extra request for step 1 (S&P quote),
# after the 7 were exhausted (one was spent at 02:05 on an expired token).
EXTRA_APPROVALS = {1: 1}
SPACING_SECONDS = 5


def _clock_in(now, start, end):
    t = now.astimezone(IST).time()
    return start <= t <= end if start <= end else (t >= start or t <= end)


def venue_open_now(venue, now):
    """Regular session open right now (weekday, listed holidays, local hours)."""
    hours = {"TSE": ("Asia/Tokyo", dtime(9), dtime(15, 30)),
             "HKEX": ("Asia/Hong_Kong", dtime(9, 30), dtime(16)),
             "NYSE": ("America/New_York", dtime(9, 30), dtime(16))}
    from zoneinfo import ZoneInfo
    tz, start, end = hours[venue]
    local = now.astimezone(ZoneInfo(tz))
    trading = sessions.is_trading_day(venue, local.date())
    return bool(trading) and start <= local.time() <= end, trading


def ist_weekday(now):
    return now.astimezone(IST).weekday() < 5


def select_usdinr_monthly(rows, now, roll_hours=72):
    """Nearest MONTHLY (weekly=false) USDINR future expiring > roll_hours from now."""
    cutoff = now + timedelta(hours=roll_hours)
    found = []
    for r in rows:
        if (r.get("segment") == "NCD_FO" and r.get("instrument_type") == "FUT"
                and str(r.get("trading_symbol", "")).startswith("USDINR ") and r.get("weekly") is False):
            expiry = datetime.fromtimestamp(r["expiry"] / 1000, IST)
            if expiry > cutoff:
                found.append((expiry, r))
    if not found:
        raise LookupError("no monthly USDINR future in the master")
    found.sort(key=lambda x: x[0])
    expiry, r = found[0]
    return {"instrument_key": r["instrument_key"], "trading_symbol": r.get("trading_symbol"),
            "expiry": expiry.isoformat(), "lot_size": r.get("lot_size"), "weekly": r.get("weekly")}


class Validator:
    def __init__(self, config, client=None, clock=None, sleeper=time.sleep):
        self.config = config
        self.root = Path(config.data_dir)
        self.clock = clock or (lambda: datetime.now(IST))
        self.sleep = sleeper
        self.client = client or ReadOnlyClient(token_provider=env_file_token(config.credentials_env_file))
        self.counter_path = self.root / "_budget" / "live_validation.json"
        self.results = []

    # ------------------------------------------------------------- counter
    def _counter(self):
        if not self.counter_path.exists():
            return {"used": 0, "succeeded_steps": []}
        try:
            return json.loads(self.counter_path.read_text(encoding="utf-8"))
        except ValueError:
            return {"used": LIFETIME_CAP, "succeeded_steps": [], "corrupt": True}   # fail closed

    def _save_counter(self, state):
        self.counter_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.counter_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(self.counter_path)

    # --------------------------------------------------------------- steps
    def steps(self, now):
        """step -> (description, precondition_fn -> (ok, reason, identity), request_fn)."""
        def master(segment):
            return masters.load_master(self.root, segment, now)

        def global_identity(key):
            rows, info = master("global")
            state = gi.verify_catalog(rows)[key]
            if state["state"] != "MASTER_MATCH":
                return False, f"master mapping {state['state']}", None
            return True, "ok", {"instrument_key": key, "master_name": state["master_name"],
                                "latency": state.get("latency"), "master_sha256": info["sha256"][:16]}

        def asia_key():
            for key, venue in (("GLOBAL_INDEX|^N225", "TSE"), ("GLOBAL_INDEX|^HSI", "HKEX")):
                if venue_open_now(venue, now)[0]:
                    return key
            return None

        def pre_sp():
            ok, why, ident = global_identity("GLOBAL_INDEX|^GSPC")
            if ident:
                ident["venue_open_now"] = venue_open_now("NYSE", now)[0]
            return ok, why, ident

        def pre_asia():
            key = asia_key()
            if key is None:
                return False, "neither Tokyo nor Hong Kong is in session now", None
            return global_identity(key)

        def pre_gift():
            if not ist_weekday(now) or not (_clock_in(now, dtime(6, 30), dtime(15, 40))
                                            or _clock_in(now, dtime(16, 35), dtime(2, 45))):
                return False, "GIFT Nifty not in session (weekday 06:30-15:40 / 16:35-02:45 IST)", None
            return global_identity("GLOBAL_INDEX|SGX NIFTY")

        def pre_mcx():
            if not ist_weekday(now) or not _clock_in(now, dtime(9, 0), dtime(23, 30)):
                return False, "MCX not in session (weekday 09:00-23:30 IST)", None
            rows, info = master("MCX")
            contract = mcx_crude.select_front_month(rows, now)
            return True, "ok", dict(contract, master_sha256=info["sha256"][:16])

        def pre_usdinr():
            if not ist_weekday(now) or not _clock_in(now, dtime(9, 15), dtime(16, 45)):
                return False, "NSE currency derivatives not in session (weekday ~09:00-17:00 IST)", None
            rows, info = master("NSE")
            return True, "ok", dict(select_usdinr_monthly(rows, now), master_sha256=info["sha256"][:16])

        def pre_news():
            rows, info = master("NSE")
            companies = news_upstox.load_universe(ROOT / "intel" / "news_universe.json", rows)
            return True, "ok", {"instrument_keys": [c["instrument_key"] for c in companies[:5]],
                                "symbols": [c["symbol"] for c in companies[:5]],
                                "master_sha256": info["sha256"][:16]}

        def pre_daily():
            return global_identity("GLOBAL_INDEX|^N225")

        today = now.astimezone(IST).date()
        return {
            1: ("S&P 500 quote", pre_sp, lambda i: self.client.quote(i["instrument_key"])),
            2: ("Nikkei or Hang Seng quote (whichever is in session)", pre_asia,
                lambda i: self.client.quote(i["instrument_key"])),
            3: ("GIFT Nifty quote", pre_gift, lambda i: self.client.quote(i["instrument_key"])),
            4: ("MCX crude front-month quote", pre_mcx, lambda i: self.client.quote(i["instrument_key"])),
            5: ("USD/INR monthly future quote", pre_usdinr, lambda i: self.client.quote(i["instrument_key"])),
            6: ("Company news (5 keys)", pre_news, lambda i: self.client.news(i["instrument_keys"])),
            7: ("Nikkei daily history (14 days)", pre_daily,
                lambda i: self.client.daily_candles(i["instrument_key"], today, today - timedelta(days=14))),
        }

    def _global_checks(self, now):
        # Owner approval: validate only during a trading session, i.e. an IST weekday.
        if not ist_weekday(now):
            return "not a trading weekday (approval covers trading sessions only)"
        if self.config.in_network_pause(now):
            return "inside the 09:25-09:35 network pause"
        health, why = trading_health(self.config.trading_status_file, now)
        if health in PAUSE_STATES:
            return f"trading system {health}: {why} (validation cancelled)"
        return None

    def run(self, wanted, dry=False):
        for step in wanted:
            now = self.clock()
            state = self._counter()
            entry = {"step": step, "at": now.isoformat()}
            self.results.append(entry)
            blocked = self._global_checks(now)
            if blocked is None and step in state.get("succeeded_steps", []):
                blocked = "step already validated"
            extra_used = state.get("extra_used", {}).get(str(step), 0)
            use_extra = state["used"] >= LIFETIME_CAP and extra_used < EXTRA_APPROVALS.get(step, 0)
            if blocked is None and state["used"] >= LIFETIME_CAP and not use_extra:
                blocked = "lifetime cap of 7 validation requests reached"
            if blocked is None:
                description, pre, request = self.steps(now)[step]
                entry["description"] = description
                try:
                    ok, why, identity = pre()
                except (masters.MasterUnavailable, LookupError, mcx_crude.ContractSelectionError,
                        news_upstox.UniverseError) as error:
                    ok, why, identity = False, f"identity not confirmed: {error}", None
                entry["identity"] = identity
                if not ok:
                    blocked = why
            if blocked:
                entry["outcome"] = f"NOT RUN: {blocked}"
                continue
            if dry:
                entry["outcome"] = "PLAN OK (no request made)"
                continue
            if use_extra:                                          # reserve BEFORE the request
                state.setdefault("extra_used", {})[str(step)] = extra_used + 1
            else:
                state["used"] += 1
            self._save_counter(state)
            self.client.gate.arm()
            started = self.clock()
            try:
                payload = request(identity)
                entry["http"] = "200 success"
                entry["shape"] = describe(payload)
                entry["analysis"] = self.analyse(step, payload, identity, started)
                entry["outcome"] = "VALIDATED" if entry["analysis"].get("adapter_accepts") else "UNEXPECTED"
                if entry["outcome"] == "VALIDATED":
                    state.setdefault("succeeded_steps", []).append(step)
                    self._save_counter(state)
            except ReadError as error:
                entry["http"] = error.kind
                entry["outcome"] = "FAILED (not retried)"
            except (SchemaMismatch, ValueError) as error:
                entry["outcome"] = f"UNEXPECTED: {str(error)[:200]}"
            finally:
                self.client.gate.disarm()
            self.sleep(SPACING_SECONDS)
        return self.results

    # ------------------------------------------------------------- analysis
    def analyse(self, step, payload, identity, observed):
        if step in (1, 2, 3, 4, 5):
            row = quote_row(payload, identity["instrument_key"])
            traded = epoch_ms(row.get("last_trade_time"), observed)
            out = {"row_label": next(k for k, v in payload["data"].items() if v is row),
                   "last_price": row.get("last_price"), "last_trade_time": traded.isoformat() if traded else None,
                   "last_trade_age_seconds": round((observed - traded).total_seconds(), 1) if traded else None,
                   "provider_timestamp_field": row.get("timestamp"), "ohlc": row.get("ohlc"),
                   "net_change": row.get("net_change"), "volume": row.get("volume"), "oi": row.get("oi")}
            if row.get("net_change") is not None and row.get("last_price") is not None:
                out["implied_reference_close"] = round(float(row["last_price"]) - float(row["net_change"]), 4)
            if step in (1, 2, 3):
                inst = gi.CATALOG[identity["instrument_key"]]
                record = gi.quote_record(payload, inst, observed, 1200)
                out.update(adapter_status=record["status"], adapter_flags=record["quality_flags"],
                           adapter_accepts=record["status"] in ("OK", "STALE"))
            elif step == 4:
                out["adapter_accepts"] = traded is not None and float(row.get("last_price") or 0) > 0
            else:
                out["adapter_accepts"] = traded is not None and float(row.get("last_price") or 0) > 0
                out["note"] = "USD/INR adapter stays disabled until this result is reviewed"
            return out
        if step == 6:
            check_news(payload, identity["instrument_keys"])
            articles, mapping, counts, excluded = news_upstox.normalize_rows(
                payload, identity["instrument_keys"], observed)
            ages = sorted((observed - datetime.fromisoformat(a["B_metadata"]["published_at"])).total_seconds() / 3600
                          for a in articles.values())
            return {"articles_per_key": counts, "unique_articles": len(articles), "excluded": excluded,
                    "newest_age_hours": round(ages[0], 2) if ages else None,
                    "oldest_age_hours": round(ages[-1], 2) if ages else None,
                    "metadata": payload.get("metadata"), "adapter_accepts": True}
        check_candles(payload)
        inst = gi.CATALOG[identity["instrument_key"]]
        rows = payload["data"]["candles"]
        records, rejected = gi.daily_records(payload, inst, observed)
        stamps = [r[0] for r in rows]
        listed_closures = [s for s in stamps
                           if sessions.is_trading_day("TSE", datetime.fromisoformat(s).date()) is False]
        return {"rows": len(rows), "first_stamps": stamps[:3], "last_stamps": stamps[-3:],
                "stamp_times": sorted({s[10:] for s in stamps}),
                "bars_dated_on_listed_closures": listed_closures,
                "adapter_records": len(records), "adapter_rejected": rejected,
                "adapter_invalid": [r["payload"]["session_date"] for r in records if r["status"] != "OK"],
                "adapter_accepts": bool(records) and not listed_closures}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--steps", default="1,2,3,4,5,6,7")
    args = parser.parse_args(argv)
    config = load_config()
    wanted = [int(s) for s in args.steps.split(",") if s.strip()]
    if any(s not in range(1, 8) for s in wanted):
        print("steps are 1-7", file=sys.stderr)
        return 2
    if not args.plan and not args.confirm:
        print("Pass --plan to check preconditions, or --confirm to make the requests.", file=sys.stderr)
        return 2
    validator = Validator(config)
    results = validator.run(wanted, dry=args.plan)
    if not args.plan:
        folder = Path(config.data_dir) / "validation"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"live_{datetime.now(IST):%Y%m%d_%H%M%S}.json"
        path.write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
        print(f"Report: {path}")
    for r in results:
        print(f"step {r['step']}: {r.get('description', '')} -> {r['outcome']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
