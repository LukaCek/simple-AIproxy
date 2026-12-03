"""Shadow model selection must never become admission or execution."""
import asyncio
from types import SimpleNamespace
from threading import RLock
import json
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import adaptive_router as ar


def payload(text, **extra):
    return {"messages":[{"role":"user","content":text}],**extra}


def core_stub(tmp_path):
    return SimpleNamespace(
        DB_PATH=tmp_path/"app.db",config_lock=RLock(),config_data={"groups":{"g":{}}},
        provider_cooldowns_lock=RLock(),provider_cooldowns={},
        provider_cooldown_key=lambda e:e["name"]+"::"+e["model"],
        FREE_POOL_UNAVAILABLE_SCOPE="free-pool-unavailable",
        free_pool_can_fallback_bad_request=lambda *args:False,
        provider_preflight_skip_reason=lambda p,e:e.get("preflight"),
        prepare_provider_chat_payload=lambda p,e,m:dict(p,model=m),
    )


def endpoint(name,model,**extra):
    return {"name":name,"model":model,**extra}


def config():
    return {"groups":{"g":{"profile":"quota_saver","allow_model_selection":True}},
        "capabilities":{"large":{"large-model":{"tier":"hard","tools":True}},
                        "small":{"small-model":{"tier":"easy"}},
                        "mid":{"mid-model":{"tier":"medium","tools":True}}}}


def test_complexity_examples_and_conservative_abstention():
    assert ar.analyze(payload("Prevedi Good morning."))["tier"]=="easy"
    assert ar.analyze(payload("Napiši JavaScript funkcijo."))["tier"]=="medium"
    assert ar.analyze(payload("Odpravi race condition."))["tier"]=="hard"
    assert ar.analyze(payload("Kaj zdaj?"))["confidence"]=="uncertain"
    assert ar.analyze(payload("Prevedi "+("x"*9000)))["context_partial"]
    assert ar.analyze(payload("Prevedi",tools=[{"type":"function"}]))["tools"]
    assert ar.analyze({"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"PRIVATE_IMAGE"}}]}]})["vision"]
    assert not ar.bounded_envelope(payload("hello",tools=[{"description":"x"*70000}]))


def test_model_selection_opt_in_and_reviewed_capabilities(tmp_path,monkeypatch):
    core=core_stub(tmp_path)
    monkeypatch.setattr(ar,"signals",lambda *a:({},{},{},{}))
    es=[endpoint("large","large-model"),endpoint("small","small-model"),endpoint("mid","mid-model")]
    original=json.dumps(es)
    for prompt,expected in [("Prevedi Good morning.","small"),("Napiši JavaScript funkcijo.","mid"),("Odpravi race condition.","large")]:
        d=ar.rank(core,"g",es,payload(prompt),config(),time.time())
        assert d["suggested"]["provider"]==expected
    d=ar.rank(core,"g",es,payload("Prevedi Good morning."),{},time.time())
    assert d["suggested"]["provider"]=="large"
    d=ar.rank(core,"large-model",es,payload("Prevedi Good morning."),{"groups":{"large-model":{"allow_model_selection":True}}},time.time())
    assert not d["model_selection_opt_in"]
    assert d["suggested"]["provider"]=="large"
    d=ar.rank(core,"g",es,payload("Prevedi",tools=[{"type":"function"}]),config(),time.time())
    assert d["suggested"]["provider"]=="mid"
    d=ar.rank(core,"g",es,payload("Kaj zdaj?"),config(),time.time())
    assert d["suggested"]["provider"]=="large"
    assert json.dumps(es)==original


def test_privacy_legacy_gates_and_pure_cooldown(tmp_path,monkeypatch):
    core=core_stub(tmp_path)
    monkeypatch.setattr(ar,"signals",lambda *a:({},{},{},{}))
    es=[endpoint("compute-short","m",api_mode="compute_worker",node_id="node-full",allow_private=False),
        endpoint("cool","m"),endpoint("expired","m"),endpoint("reject","m",preflight="too long")]
    core.provider_cooldowns={"cool::m":time.monotonic()+300,"expired::m":time.monotonic()-1}
    d=ar.rank(core,"g",es,payload("test"),{},time.time())
    assert d["candidates"][0]["reason"]=="privacy"
    assert d["candidates"][1]["reason"]=="legacy_cooldown"
    assert d["candidates"][3]["reason"]=="legacy_preflight"
    assert d["suggested"]["provider"]=="expired"
    assert "expired::m" in core.provider_cooldowns
    assert ar.rank(core,"g",es,payload("test",tools=[{"description":"x"*70000}]),{},time.time())["suggested"] is None


def test_rank_cached_health_quota_and_circuit(tmp_path,monkeypatch):
    core=core_stub(tmp_path)
    now=time.time()
    health={("a","m"):{"score":20,"effective_attempts":60},("b","m"):{"score":98,"effective_attempts":60}}
    quota={("b","m"):{"windows":[{"source":"reported","remaining":80,"limit":100,"observed_at":now}]}}
    monkeypatch.setattr(ar,"signals",lambda *a:(health,quota,{}, {("a","m"):"open"}))
    d=ar.rank(core,"g",[endpoint("a","m"),endpoint("b","m")],payload("test"),{},now)
    assert d["baseline"]["provider"]=="a" and d["suggested"]["provider"]=="b"
    assert d["candidates"][0]["circuit_shadow"]=="open"
    assert d["candidates"][0]["eligible"] # shadow open is only advisory
    assert ar.quota_score({"windows":[{"source":"reported","remaining":0,"limit":100,"observed_at":now-100}]},None,now)==50
    assert ar.quota_score({"windows":[{"source":"calculated","remaining":0,"limit":100,"partial":True}]},None,now)==50
    assert ar.fresh_snapshot(SimpleNamespace(path="p",snapshot={"generated_at":now-46}),"p",now,45) is None


def test_read_only_api_mcp_and_metadata_privacy(tmp_path,monkeypatch):
    core=core_stub(tmp_path)
    core.app=FastAPI()
    def verify_admin(authorized:bool=False):
        if not authorized:
            raise HTTPException(401)
    core.verify_admin=verify_admin
    monkeypatch.setattr(ar,"_service",None)
    monkeypatch.setenv("AIPROXY_ADAPTIVE_ROUTING_MODE","shadow")
    monkeypatch.setattr(ar,"signals",lambda *a:({},{},{},{}))
    ar.install(core)
    ar.observe("g",[endpoint("p","m",api_key="PRIVATE_KEY")],payload("PRIVATE_PROMPT"),"id")
    ar.outcome("id","p","m","success",200,None)
    with TestClient(core.app) as client:
        assert client.get("/admin/api/adaptive-routing").status_code==401
        r=client.get("/admin/api/adaptive-routing?authorized=true")
        assert r.status_code==200 and r.headers["cache-control"]=="no-store"
        assert r.json()["enforcement"] is False
        assert r.json()["recent"][0]["actual_last_recorded"]["outcome"]=="success"
        assert "PRIVATE_" not in r.text
        from simpleai_mcp_tools import TOOL_BY_NAME,execute
        assert TOOL_BY_NAME["adaptive_routing"]["annotations"]["readOnlyHint"]
        assert asyncio.run(execute("adaptive_routing",{},core.app))["mode"]=="shadow"
    monkeypatch.setenv("AIPROXY_ADAPTIVE_ROUTING_MODE","disabled")
    off=ar.Observer(core)
    off.observe("g",[endpoint("p","m")],payload("test"),"id")
    assert off.status()["decisions"]==0
