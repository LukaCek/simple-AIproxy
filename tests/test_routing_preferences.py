"""Opt-in group policy, persistence, API and queue budget regressions."""
import asyncio
import copy
import json
import sqlite3
import sys
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, Response
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import routing_preferences as rp


def worker(name="w", model="qwen35-0.8b-q4"):
    return {"name": name, "api_mode": "compute_worker", "model": model,
            "node_id": name, "allow_private": True}


def api(name="api", model="m"):
    return {"name": name, "api_mode": "openai_chat_completions", "model": model,
            "url": "http://api.test/v1", "api_key": "test-key-not-a-real-secret"}


def test_legacy_and_explicit_provider_order():
    es = [api("a"), worker("w1"), api("b"), worker("w2")]
    original = copy.deepcopy(es)
    assert rp.apply(es, None) is es
    assert rp.apply(es, rp.parse({"profile":"balanced"})) is es
    assert [e["name"] for e in rp.apply(es, rp.parse({"provider_selection":"prefer_workers"}))] == ["w1","w2","a","b"]
    assert [e["name"] for e in rp.apply(es, rp.parse({"provider_selection":"worker_only"}))] == ["w1","w2"]
    assert [e["name"] for e in rp.apply(es, rp.parse({"provider_selection":"cloud_only"}))] == ["a","b"]
    assert [e["name"] for e in rp.apply([es[1],es[0]], rp.parse({"profile":"fastest"}))] == ["a","w1"]
    assert [e["name"] for e in rp.apply(es, rp.parse({"profile":"fastest","provider_selection":"prefer_workers"}))] == ["w1","w2","a","b"]
    with pytest.raises(HTTPException) as exc:
        rp.apply([api()], rp.parse({"provider_selection":"worker_only"}))
    assert exc.value.status_code == 503
    assert es == original
    config = {"groups":{"g":{}}, rp.KEY:{"g":{"provider_selection":"worker_only"},
                                        "direct":{"provider_selection":"worker_only"}}}
    assert rp.get(config,"direct") is None
    assert rp.get(config,"g").provider_selection == "worker_only"


@pytest.mark.parametrize("bad", [
    [], {"profile":"bogus"}, {"profile":[]}, {"provider_selection":"invalid"},
    {"provider_selection":True}, {"max_queue_wait_seconds":True},
    {"max_queue_wait_seconds":-1}, {"max_queue_wait_seconds":601},
    {"max_queue_wait_seconds":2.5}, {"allow_prefetch":"false"},
    {"unknown":"x"},
])
def test_invalid_preferences_rejected(bad):
    with pytest.raises(ValueError):
        rp.parse(bad)


def test_one_queue_budget_and_fastest_defaults(monkeypatch):
    assert rp.parse({"profile":"fastest"}).queue_wait == 0
    assert not rp.parse({"profile":"fastest"}).prefetch
    assert rp.parse({"profile":"fastest","max_queue_wait_seconds":20,
                     "allow_prefetch":True}).prefetch
    assert not rp.parse({"max_queue_wait_seconds":0,"allow_prefetch":True}).prefetch
    assert rp.QueueBudget(None,60).options() == {}
    now = [100.]
    monkeypatch.setattr(rp, "time", SimpleNamespace(monotonic=lambda:now[0]))
    b = rp.QueueBudget(rp.parse({"provider_selection":"prefer_workers",
                                "max_queue_wait_seconds":30,"allow_prefetch":False}),60)
    assert b.options() == {"queue_timeout":30., "allow_prefetch":False}
    now[0] += 12
    assert b.options() == {"queue_timeout":18., "allow_prefetch":False}
    now[0] += 20
    assert b.options() == {"queue_timeout":0., "allow_prefetch":False}
    assert rp.QueueBudget(rp.parse({}),42).options()["queue_timeout"] == 42


def test_policy_survives_managed_overlay_and_group_rename():
    import free_model_registry as registry
    config = {"providers":[], "groups":{"free-models":{"managed_by":registry.MANAGED_BY,
                  "strategy":"fallback","members":[]},"g":{"strategy":"round_robin","members":[]}}}
    core = SimpleNamespace(config_data=config, config_lock=RLock())
    core.save_config=lambda data:setattr(core,"config_data",data)
    rp.store(core,"free-models",{"profile":"quota_saver","allow_prefetch":False})
    assert core.config_data["groups"] == config["groups"]
    stripped=registry.strip_managed_overlay(core.config_data)
    assert "free-models" not in stripped["groups"]
    assert stripped[rp.KEY]["free-models"]["profile"] == "quota_saver"
    stripped["groups"]["free-models"]={"strategy":"fallback","members":[{"provider":"new","model":"new"}]}
    assert rp.get(stripped,"free-models").prefetch is False
    rp.store(core,"g",{"provider_selection":"worker_only"})
    rp.move_or_remove(core.config_data,"g","renamed")
    assert "g" not in core.config_data[rp.KEY]
    assert core.config_data[rp.KEY]["renamed"]["provider_selection"]=="worker_only"
    rp.move_or_remove(core.config_data,"renamed")
    assert "renamed" not in core.config_data[rp.KEY]
    rp.store(core,"free-models",None)
    assert rp.KEY not in core.config_data


def test_admin_policy_editor_is_explicit_authenticated_and_keeps_members(tmp_path,monkeypatch):
    import main_impl as core
    import yaml
    from compute_catalog import CATALOG

    config={"providers":[{"name":"p","models":["m"],"url":"http://api.test/v1","api_key":"PRIVATE_TEST_SECRET"}],
            "groups":{"g":{"strategy":"fallback","members":[{"provider":"p","model":"m"}]}}}
    monkeypatch.setattr(core,"config_data",copy.deepcopy(config))
    monkeypatch.setattr(core,"CONFIG_PATH",tmp_path/"config.yml")
    monkeypatch.setattr(core,"ADMIN_USERNAME","admin")
    monkeypatch.setattr(core,"ADMIN_PASSWORD","admin")
    client=TestClient(core.app)
    url="/admin/api/routing-preferences"
    auth=("admin","admin")
    header={"X-SimpleAI-Admin-Action":"1"}
    body={"group":"g","preferences":{"profile":"quota_saver","provider_selection":"prefer_workers",
                                     "max_queue_wait_seconds":60,"allow_prefetch":False}}
    assert client.post(url,json=body).status_code==401
    assert client.post(url,json=body,auth=auth).status_code==403
    assert client.post(url,json=body,auth=auth,headers={**header,"Origin":"https://other.invalid"}).status_code==403
    assert client.post(url,json={**body,"preferences":{"max_queue_wait_seconds":-1}},auth=auth,headers=header).status_code==400
    assert rp.KEY not in core.config_data
    page=client.get("/admin/groups",auth=auth)
    assert page.status_code==200
    assert "Routing Preferences" in page.text and "Legacy (unchanged)" in page.text
    assert "PRIVATE_TEST_SECRET" not in page.text
    assert "local/qwen35-0.8b-q4" in page.text
    saved=client.post(url,json=body,auth=auth,headers=header)
    assert saved.status_code==200,saved.text
    assert saved.json()["routing_preferences"]["effective_allow_prefetch"] is False
    assert core.config_data["groups"]["g"]==config["groups"]["g"]
    persisted=yaml.safe_load(core.CONFIG_PATH.read_text())
    assert persisted[rp.KEY]["g"]==body["preferences"]
    assert client.post(url,json={"group":"unknown","preferences":{}},auth=auth,headers=header).status_code==404
    assert client.post(url,json={"group":"g","preferences":None},auth=auth,headers=header).status_code==200
    assert rp.KEY not in core.config_data
    # A configured group may reference a catalog compute model without a
    # separately configured HTTP provider; arbitrary model IDs stay rejected.
    core.save_group("local-group","","fallback",[{"provider":"compute","model":"local/"+next(iter(CATALOG))}])
    with pytest.raises(HTTPException):
        core.save_group("bad-group","","fallback",[{"provider":"compute","model":"local/not-approved"}])


def test_queue_reservation_can_disable_prefetch(monkeypatch):
    import compute_plane as plane
    from collections import Counter, OrderedDict
    node="node"
    conn=plane.NodeConnection(ws=None,node_id=node,prefetch_capable=True)
    for k,v in (("_connections",{node:conn}),("_reservations",{node:"active"}),
                ("_prefetch_reservations",{}),("_started_reservations",{"active":(conn,"m")}),
                ("_queue_waiters",OrderedDict()),("_queue_counts",Counter())):
        monkeypatch.setattr(plane,k,v)
    async def run():
        pool=[{"node_id":node,"model":"m"}]
        with pytest.raises(plane.ComputeQueueError) as exc:
            await plane._reserve_pool(pool,timeout=.01,allow_prefetch=False)
        assert exc.value.reason=="wait_timeout"
        assert not plane._prefetch_reservations
        _,token,_,prefetch,_=await plane._reserve_pool(pool,timeout=1,allow_prefetch=True)
        assert prefetch and plane._prefetch_reservations[node]==token
        plane._release(node,token)
        assert plane._reservations[node]=="active"
    asyncio.run(run())


class FakeAPI:
    def __init__(self):
        self.calls=[]
    def build_request(self,method,url,json=None,headers=None):
        req=httpx.Request(method,url,json=json,headers=headers)
        return req
    async def send(self,req,stream=False):
        self.calls.append(req.url.host)
        body=json.loads(req.content)
        if body.get("stream"):
            return httpx.Response(200,request=req,headers={"content-type":"text/event-stream"},
                content=b'data: {"choices":[{"delta":{"content":"api"}}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200,request=req,json={"choices":[{"message":{"content":"api"}}]})
    async def aclose(self):
        pass


def test_chat_preferences_apply_to_json_and_sse_and_never_replay(tmp_path,monkeypatch):
    import main_impl as core
    import compute_plane as plane
    import adaptive_router as ar
    monkeypatch.setattr(core,"DB_PATH",tmp_path/"proxy.db")
    core.init_database()
    with sqlite3.connect(core.DB_PATH) as db:
        db.execute("INSERT INTO API_Keys(name,key,created_at) VALUES('test','routing-test','now')")
    config={"providers":[],"groups":{"g":{"strategy":"fallback","members":[]}}}
    monkeypatch.setattr(core,"config_data",config)
    monkeypatch.setattr(core,"provider_cooldowns",{})
    endpoints=[api(),worker()]
    monkeypatch.setattr(core,"resolve_requested_model",lambda group:list(endpoints))
    monkeypatch.setattr(ar,"_service",None)
    fake=FakeAPI()
    monkeypatch.setattr(core,"http_client",fake)
    seen=[]
    mode=["success"]

    async def forward(endpoint,payload,**kwargs):
        seen.append((endpoint["name"],kwargs))
        kwargs["on_selected"](endpoint)
        if mode[0]=="queue":
            raise plane.ComputeQueueError("wait_timeout")
        if mode[0]=="uncertain":
            raise plane.ComputeInferenceError("uncertain","transport_lost")
        if payload.get("stream"):
            async def parts():
                yield b'data: {"choices":[{"delta":{"content":"local"}}]}\n\n'
                yield b'data: [DONE]\n\n'
            return StreamingResponse(parts(),media_type="text/event-stream")
        return Response(content='{"choices":[{"message":{"content":"local"}}]}',media_type="application/json")

    monkeypatch.setattr(plane,"forward",forward)
    client=TestClient(core.app)
    def call(stream=False):
        return client.post("/v1/chat/completions",headers={"Authorization":"Bearer routing-test"},
                           json={"model":"g","stream":stream,"messages":[{"role":"user","content":"test"}]})
    for stream in (False,True):
        config.pop(rp.KEY,None)
        mode[0]="success"
        seen.clear()
        fake.calls.clear()
        assert call(stream).status_code==200
        assert fake.calls==["api.test"] and not seen
        config[rp.KEY]={"g":{"provider_selection":"worker_only","max_queue_wait_seconds":7,"allow_prefetch":False}}
        fake.calls.clear()
        r=call(stream)
        assert r.status_code==200,r.text
        assert "local" in r.text and not fake.calls
        assert 0<seen[-1][1]["queue_timeout"]<=7
        assert seen[-1][1]["allow_prefetch"] is False
        mode[0]="queue"
        assert call(stream).status_code==503
        assert not fake.calls
        config[rp.KEY]["g"]["provider_selection"]="prefer_workers"
        assert call(stream).status_code==200
        assert fake.calls==["api.test"]
        fake.calls.clear()
        mode[0]="uncertain"
        assert call(stream).status_code==502
        assert not fake.calls
        seen.clear()
        config[rp.KEY]["g"]["provider_selection"]="cloud_only"
        assert call(stream).status_code==200
        assert fake.calls==["api.test"] and not seen
        fake.calls.clear()
        config[rp.KEY]["g"]={"profile":"fastest","provider_selection":"any"}
        endpoints[:]=[worker(),api()]
        assert call(stream).status_code==200
        assert fake.calls==["api.test"] and not seen
        endpoints[:]=[api(),worker()]
    config[rp.KEY]["g"]={"provider_selection":"invalid"}
    fake.calls.clear()
    assert call().status_code==503
    assert not fake.calls and not seen


def test_queue_budget_never_exceeds_limit_due_to_float_rounding(monkeypatch):
    now = [1.05]
    monkeypatch.setattr(rp, "time", SimpleNamespace(monotonic=lambda: now[0]))
    assert (now[0] + 7) - now[0] > 7
    budget = rp.QueueBudget(rp.parse({"max_queue_wait_seconds":7}),60)
    assert budget.options()["queue_timeout"] == 7
    now[0] += 2
    assert 0 < budget.options()["queue_timeout"] <= 5.000000000000002
    now[0] += 6
    assert budget.options()["queue_timeout"] == 0
