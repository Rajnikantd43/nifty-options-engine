"""Post-blind, read-only quantitative audit checks. No provider calls or promotion."""
import csv
import hashlib
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from research.independent_weekend_audit import ROOT, OUT, HISTORY, load


HASHES = {}


def read(path):
    path = Path(path)
    raw = path.read_bytes()
    HASHES[str(path)] = hashlib.sha256(raw).hexdigest()
    return raw.decode("utf-8-sig")


def csvrows(path):
    csv.field_size_limit(10**9)
    return list(csv.DictReader(read(path).splitlines()))


def compare_blind():
    from research.regime_study import vx1_rows, signed_efficiency
    nifty, _ = load("NIFTY")
    vix, _ = load("VIX")
    days = [SimpleNamespace(date=d, bars=b) for d,b in sorted(nifty.items()) if len(b) >= 70][1:]
    got, skipped = vx1_rows(days, vix)
    independent = csvrows(OUT / "blind_vx1.csv")
    by = {r["timestamp"][:16]: r for r in independent}
    diffs = []
    for r in got:
        other = by[r["day"]+"T"+r["clock"]]
        diffs.append(max(abs(float(other["x"])-r["x"]), abs(float(other["y"])-r["y"])))
    er = csvrows(OUT / "blind_er1.csv")
    trades = csvrows(HISTORY / "backtests/baseline_20261013.csv")
    tby = {(r["day"], r["opened"]): r for r in trades if r["day"] <= "2026-01-31"}
    ediffs = [abs(float(r["s"])-signed_efficiency(SimpleNamespace(bars=nifty[r["day"]]), r["opened"],
                                                tby[(r["day"], r["opened"])]["direction"])) for r in er]
    # Independently sum each observed ISO week, then reproduce the registered
    # Python RNG choices; no need to call the target's expensive report runner.
    cuts = np.quantile([float(r["x"]) for r in independent], [1/3, 2/3])
    weeks = {}
    for r in independent:
        key = datetime.fromisoformat(r["timestamp"]).isocalendar()[:2]
        a = weeks.setdefault(key, [0.,0.,0.,0.])
        x,y = float(r["x"]), float(r["y"])
        if x < cuts[0]: a[0] += y; a[1] += 1
        if x >= cuts[1]: a[2] += y; a[3] += 1
    rng = random.Random(20261017)
    a = np.array(list(weeks.values()))
    ix = np.array([rng.choices(range(len(a)), k=len(a)) for _ in range(10000)])
    totals = a[ix].sum(axis=1)
    ds = np.sort(totals[:,2]/totals[:,3]-totals[:,0]/totals[:,1])
    top = np.sort(totals[:,2]/totals[:,3])
    return dict(vx_rows=len(got), vx_skips=skipped, max_xy_difference=max(diffs),
                er_rows=len(er), max_efficiency_difference=max(ediffs), weeks=len(a),
                D_97_5_ci=[float(ds[125]),float(ds[9874])], top_97_5_ci=[float(top[125]),float(top[9874])])


def session_data():
    out = []
    hist = csvrows(HISTORY / "index/NIFTY_5m_2026-10.csv")
    hby = {r["timestamp"]: r for r in hist}
    for d in ("2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16"):
        p = ROOT / "data" / d
        item = dict(day=d)
        for interval in (1, 5):
            rr = csvrows(p / f"candles_{interval}m.csv")
            own = [r for r in rr if r["timestamp"][:10] == d and r["instrument_key"] == "NSE_INDEX|Nifty 50"
                   and "09:15" <= r["timestamp"][11:16] <= ("15:14" if interval == 1 else "15:10")]
            counts = Counter(r["timestamp"] for r in own)
            invalid = sum(not all(math.isfinite(float(r[k])) and float(r[k]) > 0 for k in ("open", "high", "low", "close"))
                          or not float(r["low"]) <= min(float(r["open"]), float(r["close"])) <= max(float(r["open"]),float(r["close"])) <= float(r["high"]) for r in own)
            item[str(interval)+"m"] = dict(rows=len(own), duplicate_rows=sum(c-1 for c in counts.values()), invalid_ohlc=invalid,
                not_closed=sum(r["closed"] != "true" for r in own), bad_offset=sum(not r["timestamp"].endswith("+05:30") for r in own),
                zero_ticks=sum(float(r.get("tick_count") or 0)==0 for r in own))
            if interval == 5:
                diff = [abs(float(r["close"])-float(hby[r["timestamp"]]["close"])) for r in own if r["timestamp"] in hby]
                item["history_comparison"] = dict(over_half_point=sum(v>.5 for v in diff), maximum=max(diff, default=None))
        chain = csvrows(p / "option_chain.csv")
        item["chain"] = dict(rows=len(chain), after_1540=sum(r["timestamp"][11:16] > "15:40" for r in chain),
                             distinct_fetches=len({r["timestamp"] for r in chain}),
                             has_quote_size="ce_bid_qty" in chain[0] if chain else False)
        snaps = csvrows(p / "decision_inputs.csv")
        future = intervals = 0
        settings_ids = set()
        for r in snaps:
            doc = json.loads(r["input_json"])
            inp = doc["inputs"]
            now = datetime.fromisoformat(inp["now"])
            chain = inp.get("option_chain")
            if chain and datetime.fromisoformat(chain["fetched_at"]) > now: future += 1
            settings_ids.add(hashlib.sha256(json.dumps({k:doc.get(k) for k in ("strategy","risk","instruments","feed")},sort_keys=True).encode()).hexdigest()[:16])
        item["snapshots"] = dict(rows=len(snaps), chain_after_decision=future, effective_setting_versions=len(settings_ids))
        out.append(item)
    return out


def f3_quality():
    from research.orderflow_bars import bars
    result = []
    for day in ("2026-10-13","2026-10-14","2026-10-15","2026-10-16"):
        path = max((Path("C:/NiftyData/ticks")/day).glob("NSE_FO_*.jsonl"),key=lambda p:p.stat().st_size)
        data = [json.loads(s) for s in read(path).splitlines() if s.strip()]
        ts = sorted(datetime.fromisoformat(r["recv"]) for r in data if "09:15" <= r["recv"][11:16] < "15:30")
        grouped=defaultdict(list)
        for t in ts:
            grouped[t.replace(minute=t.minute-t.minute%5,second=0,microsecond=0)].append(t)
        edges = 0
        for start, stamps in grouped.items():
            times = [start] + stamps + [start+timedelta(minutes=5)]
            if max((b-a).total_seconds() for a,b in zip(times,times[1:])) > 10: edges += 1
        original = bars(day)
        result.append(dict(day=day, frames=len(ts), observed_buckets=len(grouped), missing_buckets_75=75-len(grouped),
                           original_gapped=sum((r["max_gap_s"] or 0)>10 for r in original),
                           gapped_including_bucket_edges=edges,
                           cross_bucket_gaps_over10=sum((b-a).total_seconds()>10 and a.minute//5 != b.minute//5 for a,b in zip(ts,ts[1:])),
                           zero_volume_resets=sum(b.get("vtt",0)<a.get("vtt",0) for a,b in zip(data,data[1:]) if a.get("vtt") is not None and b.get("vtt") is not None)))
    return result


def execution_checks():
    from app.config.settings import load_settings
    from app.positions.charges import order_charges
    from research import option_sim as sim
    settings = load_settings()  # never serialize credentials or config here
    result = {}
    read(HISTORY / "options/expiries.json")
    original = sim.half
    try:
        for strategy in ("S1","S3","S4","S5"):
            trades = [r for r in csvrows(HISTORY / f"screens/{strategy}_optwindow.csv") if sim.IS_START <= r["day"] <= sim.IS_END]
            for t in trades:
                expiry = sim.expiry_for(t["day"])
                if not expiry:
                    continue
                base = HISTORY / "options" / expiry
                kind = "CE" if t["direction"] == "LONG" else "PE"
                strike = int(round(float(t["entry"]) / 50.0) * 50)
                for p in (base / ".complete", base / "contracts.json", base / f"{kind}_{strike}.csv"):
                    if p.exists() and str(p) not in HASHES:
                        read(p)
            arms={}
            for factor in (1.,.48):
                sim.half=lambda p,f=factor: f*original(p)
                priced = [sim.price_trade(t,"BUY",settings)[0] for t in trades]
                valid = [p for p in priced if p]
                arms[str(factor)]=dict(priced=len(valid), unpriced=len(priced)-len(valid),
                     mean_proxy_r=statistics.fmean(p["R"] for p in valid), net=sum(p["net"] for p in valid))
            result[strategy]=arms
    finally:
        sim.half=original
    nofees = replace(settings,risk=replace(settings.risk,charges_enabled=True,brokerage_per_order=0,
        exchange_txn_percent=0,sebi_fee_percent=0,gst_percent=0,stt_sell_percent=.15,stamp_duty_buy_percent=.003))
    result["charge_side_control"]={s:order_charges(100,65,s,nofees) for s in ("BUY","SELL")}
    result["fee_assumptions"] = {k: getattr(settings.risk, k) for k in (
        "charges_enabled", "brokerage_per_order", "exchange_txn_percent",
        "sebi_fee_percent", "gst_percent", "stt_sell_percent", "stamp_duty_buy_percent")}
    return result


def finality():
    runs=[]
    for p in sorted((ROOT / "data/runs").glob("*.json")):
        r=json.loads(read(p))
        if r.get("day","") >= "2026-10-14":
            runs.append({k:r.get(k) for k in ("day","run_id","state","started_at","closed_at","shadow_state","orderflow_state","cleanup")})
    receipts={}
    for day in ("2026-10-14","2026-10-15","2026-10-16"):
        count=late=mismatch=postcontinuous=0
        for p in (ROOT / "data/shadow_agents" / day / "forecasts").glob("*.json"):
            r=json.loads(read(p)); count+=1
            for f in r["prediction"].get("forecasts",[]):
                target=datetime.fromisoformat(f["target_time"])
                late += datetime.fromisoformat(r["recorded_at"]) >= target
                postcontinuous += target.strftime("%H:%M") > "15:15"
            cp=p.parent.parent / p.name.replace("forecast-","cycle-")
            if cp.exists():
                c=json.loads(read(cp))
                a={k:v for k,v in r["prediction"].items() if k != "forecasts"}
                b={k:v for k,v in c["prediction"].items() if k != "forecasts"}
                mismatch += a!=b or [{k:v for k,v in f.items() if k!="evaluation"} for f in r["prediction"].get("forecasts",[])] != [{k:v for k,v in f.items() if k!="evaluation"} for f in c["prediction"].get("forecasts",[])]
        receipts[day]=dict(records=count, late_receipts=late, immutable_vs_mutable_mismatch=mismatch, targets_after_continuous_close=postcontinuous)
    return dict(runs=runs,forecasts=receipts)


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    code = list((ROOT/"research/decision").glob("*.py")) + [ROOT/p for p in (
        "research/regime_study.py","research/orderflow_bars.py","scripts/claude_structure.py",
        "scripts/claude_chart_snapshot.py","scripts/chart_snapshot.js","app/analysis/shadow_agents.py",
        "research/forecast_scorecard.py","research/daily_evidence.py","intel/collector.py",
        "app/reports/early_alerts.py","research/independent_weekend_audit.py","research/weekend_audit_checks.py")]
    for p in code: read(p)
    result={"scope":"EXPOSED retrospective audit, no OOS admission or production mutation",
            "blind_comparison":compare_blind(),"sessions":session_data(),"f3":f3_quality(),
            "execution":execution_checks(),"finality":finality()}
    result["input_hashes"]=HASHES
    result["mutated_inputs_during_audit"]=[p for p,h in HASHES.items() if hashlib.sha256(Path(p).read_bytes()).hexdigest()!=h]
    (OUT/"checks.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k not in ("input_hashes","finality")},indent=2))
    print(json.dumps(result["finality"],indent=2))


if __name__=="__main__":
    main()
