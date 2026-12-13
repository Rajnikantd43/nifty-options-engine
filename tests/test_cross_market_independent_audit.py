"""Independent remediation audit. Strict xfails document OPEN defects.

2026-10-21 (Claude, docs/CODEX_AUDIT_REMEDIATION.md): the 11 strict xfails were converted
to passing regressions after the fixes; only the xfail markers were removed, bodies unchanged.

All mutation is confined to pytest temporary files. No provider, email or orders.
"""
import json
from datetime import datetime, timedelta
from dataclasses import replace

import pytest

from app.utils.time_utils import IST
from app.reports import morning_brief as mb, early_alerts as ea
from research.decision import vx1_forward as vf
from tests.test_vx1_forward import DAY, inputs_at, settings


def fake_forecast(day="2026-10-21"):
    return dict(status="FORECAST", day=day, slot="10:15", bar_start=f"{day}T10:15:00+05:30",
                bar_close=23000., iv_per_bar=.001, tercile=2, p_move_ge_9=.816,
                hurdle_60m_pts=None, protocol="WRONG", code_sha="wrong",
                created_at=f"{day}T12:00:00+05:30", due_at=f"{day}T11:20:00+05:30")


def official(day):
    t = datetime.fromisoformat(day+"T09:15:00+05:30")
    return {(t+timedelta(minutes=i*5)).strftime("%H:%M"): 23000.+i for i in range(75)}


@pytest.mark.parametrize("day", ["2026-10-20", "2026-10-21"])
def test_score_rejects_exposed_or_immature_invalid_receipts(tmp_path, monkeypatch, day):
    (tmp_path/"forecasts.jsonl").write_text(json.dumps(fake_forecast(day))+"\n")
    monkeypatch.setattr(vf, "official_closes", lambda d, history_dir=None: official(d))
    assert vf.score(tmp_path, now=datetime.fromisoformat(day+"T10:30:00+05:30")) == 0


def test_eligible_sessions_require_unique_forward_forecasts(tmp_path, monkeypatch):
    row = dict(day="2026-10-20", forecast_key="2026-10-20|10:15")
    (tmp_path/"scores.jsonl").write_text((json.dumps(row)+"\n")*24)
    monkeypatch.setattr(vf, "official_closes", lambda d, history_dir=None: official(d))
    assert vf.eligible_sessions(tmp_path) == []


def test_step_rejects_future_snapshot(tmp_path):
    now = DAY.replace(hour=10, minute=20, second=5)
    inp = inputs_at(now+timedelta(seconds=60), [23000.+i for i in range(14)])
    out = tmp_path/"vx"
    vf.step(settings(tmp_path), now, out, lambda *a: ((inp,65,"fixture"),None))
    assert all(r["status"] != "FORECAST" for r in vf._read(out/"forecasts.jsonl"))


def test_compute_rejects_infinite_vix():
    inp=inputs_at(DAY.replace(hour=10,minute=20), [23000.+i for i in range(14)], float("inf"))
    assert vf.compute(inp,"10:15",65,None)[0] is None


def test_forecast_slot_commit_is_exclusive(tmp_path, monkeypatch):
    now=DAY.replace(hour=10,minute=20,second=5)
    inp=inputs_at(now, [23000.+i for i in range(14)])
    s=settings(tmp_path); out=tmp_path/"vx"
    monkeypatch.setattr(vf,"_read",lambda p: [])  # two writers both observed no committed slot
    for _ in range(2):
        vf.step(s,now,out,lambda *a: ((inp,65,"fixture"),None))
    assert len((out/"forecasts.jsonl").read_text().splitlines()) == 1


def test_brief_track_record_is_counts_only_until_registered_gate(monkeypatch):
    monkeypatch.setattr(mb,"ledger_rows",lambda p: [dict(day="2026-10-21",lean_version=mb.LEAN_VERSION,
        scored_at="2026-10-22",gap_correct="True",lean_correct="True")])
    assert not {"gap_hits","lean_hits"}.intersection(mb.track_record("unused"))


def test_brief_ledger_preserves_news_weight(tmp_path):
    result=dict(gap_call="UNAVAILABLE",lean="MIXED",score=0,lean_version=mb.LEAN_VERSION)
    mb.record_lean(tmp_path/"ledger.csv",DAY.date(),DAY.replace(hour=9),{"close":23000},result,
                   {"score":.3,"events":4,"weight":9})
    assert float(mb.ledger_rows(tmp_path/"ledger.csv")[0]["news_weight"]) == 9


def test_future_gift_cannot_supply_gap(monkeypatch):
    now=DAY.replace(hour=9); base=now-timedelta(hours=17,minutes=30)
    def rec(t,price):
        return dict(status="OK",available_at=min(t,now).isoformat(),payload=dict(instrument_key=mb.GIFT,
             last_trade_time=t.isoformat(),last_price=price,net_change=10))
    rows=[rec(base,23000),rec(now+timedelta(minutes=10),23100)]
    monkeypatch.setattr(mb,"intel_records",lambda root,source,*a: rows if source=="global_indices" else [])
    g=mb.global_section(None,base,now)
    assert mb.GIFT not in g["since_nifty_close"]


def test_relevant_high_importance_headline_can_escape_section_rule():
    from intel.sources.relevance_rule import excluded
    r=dict(source="public_news_feeds",payload=dict(feed_id="the_hindu",
       url="https://www.thehindu.com/education/government-announces-major-tax-and-bank-loan-policy/article123.ece",
       headline="Government announces nationwide bank loan waiver and major fiscal package",
       importance="HIGH"))
    assert excluded(r) is None


@pytest.mark.parametrize("quadrant", ["LONG_BUILDUP","SHORT_BUILDUP","SHORT_COVERING","LONG_UNWINDING"])
def test_rejected_cues_cannot_change_any_vote(quadrant):
    g=dict(since_nifty_close={},rows=[])
    s=dict(status="OK",close=23000,close_location=.8)
    a=mb.lean(s,{}, {},g,{})
    for dc,dp in [(1e9,-1e9),(-1e9,1e9),(0,1e9)]:
        b=mb.lean(s,dict(status="OK",net_call_oi_change=dc,net_put_oi_change=dp),
                  dict(status="OK",quadrant=quadrant),g,{})
        assert {k:a[k] for k in ("votes","score","active","lean","gap_call")} == {
            k:b[k] for k in ("votes","score","active","lean","gap_call")}


def test_premarket_real_admission_cooldown_recovery_and_holiday(monkeypatch):
    bad={"value":True}
    monkeypatch.setattr(mb,"source_health",lambda *a: {"sources":{"global_indices":{
        "state":"AUTH_REQUIRED" if bad["value"] else "OK"}}})
    seen={}; state=dict(sent={},last_by_kind={},count=0)
    t=DAY.replace(hour=7,minute=30)
    admitted=[]
    for minute in range(96):
        now=t+timedelta(minutes=minute)
        found=ea.premarket_source_check(None,now,seen)
        admitted.extend(ea.admit(found,state,now,0))
    assert len(admitted)==2
    assert admitted[0]["at"].startswith("2026-10-21T07:35")
    assert admitted[1]["at"].startswith("2026-10-21T08:40")
    bad["value"]=False
    assert ea.premarket_source_check(None,t+timedelta(minutes=90),seen)==[] and seen=={}
    bad["value"]=True
    assert ea.premarket_source_check(None,t,{},holidays=("2026-10-21",))==[]
    assert ea.premarket_source_check(None,t.replace(day=20),{})==[]  # persistence starts
    assert ea.premarket_source_check(None,t.replace(day=20)+timedelta(minutes=6),
        {"AUTH_REQUIRED":t.replace(day=20).isoformat()})  # absent holiday configuration allows it


def test_vx1_status_does_not_publish_outcomes(tmp_path):
    (tmp_path/"scores.jsonl").write_text(json.dumps(dict(day="2026-10-21",hit_9=True,brier_9=.03))+"\n")
    result=vf.status(tmp_path)
    assert not any(s in json.dumps(result) for s in ("hit_9","brier_9","official_close","move"))


def test_stale_asia_must_not_vote():
    g=dict(since_nifty_close={},rows=[dict(key="GLOBAL_INDEX|^HSI",status="STALE",
        traded_today=True,change_pct=2.)])
    assert mb.lean({}, {}, {}, g, {})["votes"] == []


def test_global_rotation_reaches_hsi_without_network(monkeypatch):
    from types import SimpleNamespace
    from intel.sources import global_indices as gi
    cfg=json.loads((__import__('pathlib').Path(__file__).resolve().parents[1]/'intel/intel_config_news.json').read_text())
    requested=[]
    client=SimpleNamespace(gate=None,quote=lambda key: requested.append(key))
    source=gi.GlobalIndicesSource(client,cfg['sources']['global_indices']['options'])
    monkeypatch.setattr(gi,'quote_record',lambda *args: {})
    for _ in range(9): source.poll(DAY)
    assert requested==cfg['sources']['global_indices']['options']['quote']
    assert requested.count('GLOBAL_INDEX|^HSI')==1


def test_vx1_has_no_import_consumer_in_production_decision_modules():
    import ast
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    for base in ('app/engine','app/analysis','app/risk','app/execution','research/lab'):
        for path in (root/base).rglob('*.py'):
            tree=ast.parse(path.read_text(encoding='utf-8-sig'))
            for node in ast.walk(tree):
                if isinstance(node,ast.ImportFrom):
                    assert 'vx1_forward' not in (node.module or '')
                    assert all(a.name!='vx1_forward' for a in node.names)
                elif isinstance(node,ast.Import):
                    assert all('vx1_forward' not in a.name for a in node.names)
