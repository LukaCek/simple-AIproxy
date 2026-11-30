"""Observe-only health tests using isolated SQLite; no upstream requests."""
from datetime import datetime, timezone
import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import provider_health as h
import main_impl as core


def test_classification():
    for action,status,category,expected in [
        ("success",200,None,"success"),("success",502,None,"unknown"),
        ("stream_error",200,None,"failed"),("stream_cancelled",200,None,"cancelled"),
        ("fallback",429,None,"rate_limited"),("fallback",403,None,"access_denied"),
        ("fallback",401,None,"access_denied"),("fallback",410,None,"model_unavailable"),
        ("fallback",404,None,"unknown"),("fallback",422,None,"request_rejected"),
        ("retry_sanitized",400,None,"request_rejected"),
        ("fallback",503,None,"failed"),("fallback_exception",502,None,"unknown"),
        ("fallback_exception",502,"timeout","failed"),("fallback_exception",502,"network","failed"),
        ("preflight_skip",None,None,"skipped"),("cooldown_skip",None,None,"skipped"),
        ("privacy_skip",None,None,"skipped"),("unrecognized",200,None,"unknown")]:
        assert h.classify_attempt(action,status,category)==expected


def test_score_smoothing_decay_exclusions_and_latency():
    now=1700000000.0
    def row(kind,age=0,**kw):
        return {"kind":kind,"at":now-age*3600,**kw}
    base=[row("success",elapsed_ms=100,first_response_ms=20) for _ in range(20)]
    baseline=h.summary(base,now,24)
    assert baseline["score"]==91.7
    assert baseline["effective_attempts"]==20
    assert baseline["latency"]["total"]=={"samples":20,"p50_ms":100.0,"p95_ms":100.0}
    exclusions=[row(k) for k in ("cancelled","skipped","unknown","request_rejected","running")]
    assert h.summary(base+exclusions,now,24)["score"]==baseline["score"]
    assert h.summary(base+[row("rate_limited")],now,24)["score"]<baseline["score"]
    recent=h.summary(base+[row("failed") for _ in range(10)],now,168)
    older=h.summary(base+[row("failed",48) for _ in range(10)],now,168)
    assert recent["score"]<older["score"]
    assert h.summary(base[:9],now,24)["score"] is None
    assert h.summary([row("success",72)]*20,now,168)["stale"]
    assert h.summary([row("success",72)]*20,now,24)["total"]==0
    small=h.summary([row("success",elapsed_ms=0),row("failed",elapsed_ms=999)],now,24)
    assert small["latency"]["total"]["samples"]==1
    assert small["latency"]["total"]["p95_ms"] is None
    assert h.metric(float("nan")) is None
    assert h.metric(float("inf")) is None


def fixture_db(tmp_path,monkeypatch):
    path=tmp_path/"health.db"
    monkeypatch.setattr(core,"DB_PATH",path)
    core.init_database()
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS ComputeNodes (
                id TEXT PRIMARY KEY,name TEXT,revoked INTEGER,models_json TEXT);
            CREATE TABLE IF NOT EXISTS ComputeInferenceAttempts (
                id TEXT PRIMARY KEY,request_id TEXT,node_id TEXT,model TEXT,
                started_at REAL,finished_at REAL,outcome TEXT,reason TEXT,
                first_byte_ms REAL,first_output_ms REAL,elapsed_ms REAL);
        """)
    return path


def add_attempt(db,rid,number,provider,model,action,status,when,category=None):
    db.execute("""INSERT INTO ProviderAttempts
        (request_id,attempt_no,requested_model,provider_name,provider_model,status_code,
         action,error,started_at,ended_at,total_ms,created_at,health_category)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid,number,"group",provider,model,status,action,"PRIVATE_RAW_ERROR",
         h.iso(when-2),h.iso(when),2000,h.iso(when),category))


def test_snapshot_deduplicates_workers_and_only_joins_unique_timing(tmp_path,monkeypatch):
    path=fixture_db(tmp_path,monkeypatch)
    now=time.time()-10
    node="a"*32
    with sqlite3.connect(path) as db:
        add_attempt(db,"r1",1,"cloud","m","fallback",429,now)
        add_attempt(db,"r1",2,"cloud","m","success",200,now)
        add_attempt(db,"r2",1,"cloud","m","fallback_exception",502,now,"timeout")
        add_attempt(db,"r3",1,"cloud","m","preflight_skip",None,now)
        add_attempt(db,"r4",1,"compute-"+node[:8],"local","success",200,now)
        add_attempt(db,"old",1,"compute-"+node[:8],"local","success",200,now-86400)
        db.execute("""INSERT INTO Logs
            (request_id,provider_name,provider_model,status_code,stream_outcome,
             first_response_at,created_at,prompt,output)
             VALUES(?,?,?,?,?,?,?,?,?)""",
             ("r1","cloud","m",200,"completed",h.iso(now-1),h.iso(now),
              "PRIVATE_PROMPT","PRIVATE_OUTPUT"))
        db.execute("INSERT INTO ComputeNodes(id,name,revoked,models_json) VALUES(?,?,?,?)",
                   (node,"Worker",0,json.dumps({"active":"local","ready":True})))
        for aid,raw in (("one","succeeded"),("orphan","running"),("active","running")):
            db.execute("INSERT INTO ComputeInferenceAttempts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (aid,"r4",node,"local",now-2,now if raw=="succeeded" else None,
                        raw,"",20,50,2000))
    inventory={"cloud":{"models":{"m","untested"},"availability":"configured","cooldowns":{"m":"cooldown"}},
               "empty":{"models":set(),"availability":"needs_reauth","cooldowns":{}}}
    snap=h.build_snapshot(path,inventory,{node},{"active"},{"local"},time.time())
    groups={r["id"]:r for r in snap["windows"][24]}
    cloud=groups["cloud"]
    assert cloud["total"]==4
    assert cloud["counts"]["success"]==1 and cloud["counts"]["failed"]==1
    assert cloud["counts"]["skipped"]==1 and cloud["counts"]["rate_limited"]==1
    assert cloud["latency"]["first_response"]["p50_ms"]==pytest.approx(1000,abs=.1)
    assert cloud["availability"]=="some_models_cooldown"
    assert groups["empty"]["total"]==0 and groups["empty"]["availability"]=="needs_reauth"
    worker=groups[node]
    assert worker["total"]==3
    assert worker["counts"]["success"]==1 and worker["counts"]["uncertain"]==1 and worker["counts"]["running"]==1
    assert worker["latency"]["first_output"]["p50_ms"]==50
    assert not any("PRIVATE_" in json.dumps(r) for r in groups.values())
    # Duplicate matching log must not multiply counts or manufacture timing.
    with sqlite3.connect(path) as db:
        db.execute("""INSERT INTO Logs(request_id,provider_name,provider_model,status_code,
            stream_outcome,first_response_at,created_at) VALUES(?,?,?,?,?,?,?)""",
            ("r1","cloud","m",200,"completed",h.iso(now-1),h.iso(now)))
    again=h.build_snapshot(path,inventory,{node},{"active"},{"local"},time.time())
    cloud2=next(r for r in again["windows"][24] if r["id"]=="cloud")
    assert cloud2["total"]==4 and cloud2["latency"]["first_response"]["samples"]==0


def test_snapshot_cache_api_authorization_mcp_and_staleness(tmp_path,monkeypatch):
    path=fixture_db(tmp_path,monkeypatch)
    from threading import Lock
    fake_core=SimpleNamespace(DB_PATH=path,app=FastAPI(),config_lock=Lock(),config_data={"providers":[{"name":"cloud","models":["m"]}]},
        oauth_provider_connected=lambda p:False,provider_cooldown_remaining=lambda e,**kw:0,
        FREE_POOL_UNAVAILABLE_SCOPE="free")
    fake_compute=SimpleNamespace(_connections={},_active_inference_attempts=set(),CATALOG={})
    def verify_admin(authorized:bool=False):
        if not authorized:
            raise HTTPException(401)
    fake_core.verify_admin=verify_admin
    monkeypatch.setattr(h,"_service",None)
    h.install(fake_core,fake_compute)
    service=h._service
    asyncio.run(service.refresh())
    client=TestClient(fake_core.app)
    assert client.get("/admin/api/provider-health").status_code==401
    res=client.get("/admin/api/provider-health?authorized=true&provider=cloud")
    assert res.status_code==200 and res.headers["cache-control"]=="no-store"
    data=res.json()
    assert data["mode"]=="observe_only"
    assert data["providers"][0]["models"][0]["score"] is None
    assert client.get("/admin/api/provider-health?authorized=true&hours=2").status_code==400
    assert service.read(limit=1)["total_providers"]==1
    with pytest.raises(ValueError):
        service.read(limit=True)
    service.snapshot["generated_at"]-=60
    assert service.read()["status"]=="stale"
    service.refresh_failed=True
    from simpleai_mcp_tools import TOOL_BY_NAME,execute
    assert TOOL_BY_NAME["provider_health"]["annotations"]["readOnlyHint"]
    mcp_data=asyncio.run(execute("provider_health",{"provider":"cloud"},fake_core.app))
    assert mcp_data["mode"]=="observe_only" and mcp_data["providers"][0]["id"]=="cloud"
    with pytest.raises(ValueError):
        asyncio.run(execute("provider_health",{"confirm":True},fake_core.app))


def test_schema_migration_is_idempotent_and_metadata_only(tmp_path,monkeypatch):
    path=fixture_db(tmp_path,monkeypatch)
    now=datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    core.insert_provider_attempt("req",1,"group","cloud","m",502,"fallback_exception",
                                 "private",now,now,12,health_category="timeout")
    core.insert_provider_attempt("req",2,"group","cloud","m",502,"fallback_exception",
                                 "private",now,now,12,health_category="secret")
    core.init_database()
    with sqlite3.connect(path) as db:
        rows=db.execute("SELECT health_category FROM ProviderAttempts ORDER BY id").fetchall()
        assert rows==[("timeout",),(None,)]
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_provider_attempts_health_time'").fetchone()



def test_legacy_logs_missing_provider_columns_does_not_disable_health(tmp_path,monkeypatch):
    path=tmp_path/"legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE Logs (id INTEGER PRIMARY KEY,api_key TEXT,created_at TEXT NOT NULL)")
    monkeypatch.setattr(core,"DB_PATH",path)
    core.init_database()
    with sqlite3.connect(path) as db:
        add_attempt(db,"old",1,"cloud","m","success",200,time.time()-1)
    snap=h.build_snapshot(path,{},set(),set(),set(),time.time())
    assert snap["coverage"]["cloud_timing_schema_available"] is False
    assert snap["windows"][24][0]["counts"]["success"]==1
    assert snap["windows"][24][0]["latency"]["first_response"]["samples"]==0
