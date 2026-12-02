"""Quota accounting is observational, including unknown and interrupted usage."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import json
import sqlite3
import time

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import quota_manager as q


class Clock:
    def __init__(self):
        self.now=1700000000.
    def __call__(self):
        return self.now


def test_usage_parser_json_sse_split_and_duplicates():
    reader=q.UsageReader()
    payload=b'event: response.completed\r\ndata: {"type":"response.completed",\r\ndata: "response":{"usage":{"input_tokens":11,"output_tokens":5,"total_tokens":16}}}\r\n\r\n'
    for b in payload+payload:
        reader.feed(bytes([b]))
    assert reader.finish()=={"input_tokens":11,"output_tokens":5,"total_tokens":16}
    reader=q.UsageReader()
    reader.body(b'{"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}',"application/json")
    assert reader.finish()["total_tokens"]==5
    reader=q.UsageReader()
    reader.feed(b'data: '+b'x'*(q.MAX_EVENT+1)+b'\n\ndata: {"usage":{"total_tokens":7}}\n\n')
    assert reader.finish()["total_tokens"]==7
    reader=q.UsageReader()
    reader.feed(b'data: {"usage":{"total_tokens":1}}\n\ndata: {"usage":{"total_tokens":2}}\n\n')
    assert reader.finish() is None
    assert q.usage_of({"usage":{"total_tokens":True}}) is None
    assert q.usage_of({"choices":[{"delta":{"usage":{"total_tokens":7}}}]}) is None
    assert q.usage_of({"usage":{"prompt_tokens":4,"completion_tokens":5,"total_tokens":1}}) is None


def test_headers_only_known_semantics_and_retry_after():
    response=httpx.Response(429,headers={"x-ratelimit-remaining-requests":"12",
        "x-ratelimit-limit-requests":"1000","x-ratelimit-reset-requests":"2h3m4s",
        "x-ratelimit-remaining-tokens":"50","x-ratelimit-limit-tokens":"8000",
        "x-ratelimit-reset-tokens":"7.5s","retry-after":"60"})
    items,retry=q.reported_headers(response,True,1000)
    assert [x["unit"] for x in items]==["rpd","tpm"]
    assert items[0]["reset_at"]==1000+7384 and items[1]["reset_at"]==1007.5
    assert retry==1060
    assert q.reported_headers(response,False,1000)==([],1060)
    assert q.duration("NaN") is None
    assert q.header_int({"x":"-1"},"x") is None


def test_atomic_reservations_windows_and_unknown():
    clock=Clock()
    ledger=q.Ledger(clock)
    ledger.coverage_since=clock()-q.DAY-1
    key=("p","m")
    lim={"rpm":2,"tpm":100}
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets=list(pool.map(lambda _:ledger.begin(key,60,lim,False),range(8)))
    assert sum(not t.would_exceed for t in tickets)==1
    assert ledger.window(key,60,clock())["reserved_tokens"]==480
    first=tickets[0]
    first.reader.body(b'{"usage":{"total_tokens":20}}',"application/json")
    ledger.finish(first,"success")
    ledger.finish(first,"success") # idempotent
    for t in tickets[1:]:
        ledger.finish(t,"cancelled")
    w=ledger.window(key,60,clock())
    assert w["attempts"]==8 and w["reported_tokens"]==20
    assert w["estimated_tokens"]==420 and w["reserved_tokens"]==0
    assert w["missing_usage"]==7
    t=ledger.begin(key,None,lim,False)
    ledger.finish(t,"unknown")
    item=ledger.view({key:lim})[0]
    assert next(x for x in item["windows"] if x["unit"]=="tpm")["remaining"] is None
    clock.now+=61
    assert ledger.window(key,60,clock())["attempts"]==0
    assert ledger.window(key,q.DAY,clock())["attempts"]==9


def test_restart_does_not_erase_unknown_attempt(tmp_path):
    clock=Clock()
    ledger=q.Ledger(clock)
    key=("p","m")
    ledger.begin(key,100,{},False)
    _,data=ledger.export()
    path=tmp_path/"q.db"
    q.save(path,data)
    new=q.Ledger(clock)
    new.restore(q.load(path))
    assert not new.active
    assert new.window(key,60,clock())["estimated_tokens"]==100
    assert new.window(key,60,clock())["missing_usage"]==1
    assert new.view({key:{"tpm":1000}})[0]["windows"][0]["partial"]


def test_cached_codex_windows_only_allowlisted_metadata(tmp_path):
    path=tmp_path/"q.db"
    now=time.time()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE CodexQuota(provider TEXT,payload TEXT,checked_at REAL,error TEXT)")
        db.execute("INSERT INTO CodexQuota VALUES(?,?,?,?)",("codex",json.dumps({
            "windows":[{"kind":"primary","remaining_percent":20,"window_seconds":18000,"reset_at":now+300}],
            "additional_rate_limits":[{"name":"pool","windows":[{"kind":"secondary","remaining_percent":50}]}],
            "access_token":"PRIVATE_SECRET"}),now,None))
    rows=q.codex_windows(path,{"codex"})
    assert len(rows)==2 and rows[0]["remaining_percent"]==20
    assert not rows[0]["stale"] and "PRIVATE_SECRET" not in json.dumps(rows)


def test_api_mcp_and_persistence(tmp_path,monkeypatch):
    from threading import Lock
    core=SimpleNamespace(app=FastAPI(),DB_PATH=tmp_path/"q.db",
        config_lock=Lock(),config_data={"providers":[{"name":"p","models":["m"],
        "model_metadata":{"m":{"free_limits":{"rpm":1,"tpm":10}}}}]},
        estimate_request_tokens=lambda p:100)
    def verify_admin(authorized:bool=False):
        if not authorized:
            raise HTTPException(401)
    core.verify_admin=verify_admin
    monkeypatch.setattr(q,"_service",None)
    q.install(core)
    with TestClient(core.app) as client:
        endpoint={"name":"p","model":"m","url":"https://api.groq.com/openai/v1",
                  "model_metadata":{"free_limits":{"tpm":10}}}
        t=q.observe_start(endpoint,{"max_tokens":10,"messages":[{"content":"PRIVATE_PROMPT"}]})
        assert t.would_exceed
        q.observe_response(t,httpx.Response(200,headers={"content-type":"application/json"}))
        q.observe_body(t,b'{"usage":{"total_tokens":5},"text":"PRIVATE_OUTPUT"}')
        q.observe_finish(t,"success",200)
        assert q.observe_start({"api_mode":"compute_worker"}, {}) is None
        # Snapshot is asynchronous; use a synchronous test-only snapshot to
        # avoid timing-dependent polling and external requests.
        rows=q._service.ledger.view({("p","m"):{"tpm":10}})
        q._service.snapshot={"generated_at":time.time(),"rows":rows,"codex":[]}
        assert client.get("/admin/api/quotas").status_code==401
        r=client.get("/admin/api/quotas?authorized=true")
        assert r.status_code==200 and r.headers["cache-control"]=="no-store"
        assert r.json()["enforcement"] is False
        assert r.json()["models"][0]["day"]["reported_tokens"]==5
        from simpleai_mcp_tools import TOOL_BY_NAME,execute
        assert TOOL_BY_NAME["quota_management"]["annotations"]["readOnlyHint"]
        assert asyncio.run(execute("quota_management",{},core.app))["mode"]=="observe_only"
    data=q.load(core.DB_PATH)
    assert data["rows"][0]["usage"]["total_tokens"]==5
    assert "PRIVATE_" not in json.dumps(data)
