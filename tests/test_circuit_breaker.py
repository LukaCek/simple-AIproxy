"""Circuit shadow is a simulation, never an upstream policy."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace
import json
import sqlite3

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import circuit_breaker as cb
import provider_health as h


class Clock:
    def __init__(self):
        self.now=1700000000.
    def __call__(self):
        return self.now
    def advance(self,n):
        self.now+=n


def test_retry_after_seconds_dates_bounds():
    now=1700000000.
    assert cb.retry_after("120",now)==120
    assert cb.retry_after(format_datetime(datetime.fromtimestamp(now+90,timezone.utc),usegmt=True),now)==90
    for value in (None,"nan","inf","-5","0","broken","x"*200):
        assert cb.retry_after(value,now) is None
    assert cb.retry_after("999999999",now)==cb.MAX_RETRY_AFTER


def test_shared_classification_and_structured_errors():
    assert cb.classify("fallback",429)=="rate_limited"
    assert cb.classify("fallback_exception",502,"timeout")=="timeout"
    assert cb.classify("fallback_exception",502)=="unknown"
    assert cb.classify("stream_cancelled",200)=="cancelled"
    assert cb.classify("fallback",404,error='{"error":{"code":"model_not_found"}}')=="model_unavailable"
    assert cb.classify("fallback",404,error="model_not_found")=="unknown"
    assert cb.classify("fallback",403,error='{"error":{"code":"invalid_api_key"}}')=="auth_required"
    assert cb.classify("fallback",403,error="invalid_api_key")=="access_denied"
    assert cb.classify("preflight_skip",None)=="skipped"


def test_backoff_generation_half_open_and_isolation():
    clock=Clock()
    engine=cb.Engine(clock)
    key=("provider","model")
    first=engine.start(key)
    older=engine.start(key)
    engine.finish(first,"rate_limited",retry_hint="75")
    assert engine.states[key].until-clock()==75
    engine.finish(older,"success")
    assert engine.states[key].phase=="open"
    denied=engine.start(key)
    assert not denied.allowed
    engine.finish(denied,"success")
    assert engine.states[key].phase=="open"
    assert engine.start(("provider","other")).allowed
    clock.advance(75)
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets=list(pool.map(lambda _:engine.start(key),range(32)))
    probes=[t for t in tickets if t.allowed]
    assert len(probes)==1 and probes[0].probe
    engine.finish(probes[0],"rate_limited")
    assert engine.states[key].until-clock()==120
    clock.advance(120)
    next_probe=engine.start(key)
    engine.finish(next_probe,"success")
    assert engine.states[key].phase=="closed"
    assert engine.states[key].streak==0
    assert engine.states[key].would_block==32
    assert engine.states[key].ignored_outcomes==2


def test_cancelled_and_expired_probe_no_permanent_lock():
    clock=Clock()
    engine=cb.Engine(clock)
    key=("p","m")
    t=engine.start(key)
    engine.finish(t,"timeout")
    clock.advance(30)
    p=engine.start(key)
    engine.finish(p,"cancelled")
    q=engine.start(key)
    assert q.allowed and q.probe
    assert not engine.start(key).allowed
    clock.advance(cb.PROBE_LEASE)
    new=engine.start(key)
    assert new.allowed
    engine.finish(q,"success")
    assert engine.states[key].phase=="half_open"
    engine.finish(new,"success")
    assert engine.states[key].phase=="closed"


def test_health_hint_requires_recent_complete_exact_model(monkeypatch):
    now=cb.time.time()
    model={"model":"m","configured":True,"score":50,"effective_attempts":30,"stale":False,"counts":{"failed":3}}
    snapshot={"generated_at":now,"coverage":{"cloud_truncated":False},
              "windows":{1:[{"id":"p","type":"provider","configured":True,"models":[dict(model)]}],
                         24:[{"id":"p","type":"provider","configured":True,"models":[dict(model)]}]}}
    fake=SimpleNamespace(snapshot=snapshot,refresh_failed=False,path="test",core=SimpleNamespace(DB_PATH="test"))
    monkeypatch.setattr(h,"_service",fake)
    assert cb.health_hint("p","m")
    assert not cb.health_hint("p","another")
    engine=cb.Engine(Clock())
    ticket=engine.start(("p","m"))
    engine.finish(ticket,"failed",health_hint=True)
    assert engine.states[ticket.key].until-engine.clock()==40
    snapshot["coverage"]["cloud_truncated"]=True
    assert not cb.health_hint("p","m")
    snapshot["coverage"]["cloud_truncated"]=False
    snapshot["generated_at"]=now-60
    assert not cb.health_hint("p","m")


def test_persistence_restart_and_snapshot_privacy(tmp_path):
    path=tmp_path/"shadow.db"
    engine=cb.Engine()
    ticket=engine.start(("provider","model"))
    engine.finish(ticket,"rate_limited",retry_hint="90")
    _,rows,events,dropped=engine.snapshot()
    cb.save(path,rows,events,dropped)
    new=cb.Engine()
    new.restore(*cb.load(path))
    assert not new.start(ticket.key).allowed
    assert new.states[ticket.key].until==engine.states[ticket.key].until
    with sqlite3.connect(path) as db:
        raw=db.execute("SELECT payload FROM CircuitShadowSnapshot").fetchone()[0]
        assert "PRIVATE_PROMPT" not in raw
        assert json.loads(raw)["rows"]


def test_read_only_api_mcp_and_disabled(tmp_path,monkeypatch):
    core=SimpleNamespace(app=FastAPI(),DB_PATH=tmp_path/"state.db")
    def verify_admin(authorized:bool=False):
        if not authorized:
            raise HTTPException(401)
    core.verify_admin=verify_admin
    monkeypatch.setattr(cb,"_service",None)
    monkeypatch.setenv("AIPROXY_CIRCUIT_BREAKER_MODE","shadow")
    cb.install(core)
    with TestClient(core.app) as client:
        assert client.get("/admin/api/circuit-breaker").status_code==401
        endpoint={"name":"p","model":"m"}
        ticket=cb.observe_start(endpoint)
        cb.observe_finish(ticket,"fallback",429,None,'{"error":{"message":"PRIVATE_PROMPT"}}',"90")
        denied=cb.observe_start(endpoint)
        assert not denied.allowed
        cb.observe_finish(denied,"success",200,None,None,None)
        assert cb.observe_start({"name":"p","model":"m","api_mode":"compute_worker"}) is None
        cb.observe_skip(endpoint)
        r=client.get("/admin/api/circuit-breaker?authorized=true&provider=p")
        assert r.status_code==200 and r.headers["cache-control"]=="no-store"
        d=r.json()
        assert d["mode"]=="shadow" and d["enforcement"] is False
        assert d["counts"]["open"]==1 and d["would_block"]==1 and d["legacy_skips"]==1
        assert "PRIVATE_PROMPT" not in r.text
        from simpleai_mcp_tools import TOOL_BY_NAME,execute
        assert TOOL_BY_NAME["circuit_breaker"]["annotations"]["readOnlyHint"]
        assert asyncio.run(execute("circuit_breaker",{"provider":"p"},core.app))["enforcement"] is False
    assert cb.load(core.DB_PATH)[0]
    monkeypatch.setenv("AIPROXY_CIRCUIT_BREAKER_MODE","disabled")
    service=cb.Service(core)
    asyncio.run(service.start())
    assert service.read()["status"]=="disabled" and not service.ready
