"""Integration failures against fake providers; never use external credentials."""
import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

import error_policy as ep


class FakeProvider:
    def __init__(self, mode):
        self.mode=mode
        self.hosts=[]
    def build_request(self,method,url,json=None,headers=None):
        return httpx.Request(method,url,json=json,headers=headers)
    async def send(self,request,stream=False):
        self.hosts.append(request.url.host)
        if request.url.host=="first.local":
            if self.mode=="read": raise httpx.ReadTimeout("secret",request=request)
            if self.mode=="write": raise httpx.WriteTimeout("secret",request=request)
            if self.mode=="protocol": raise httpx.RemoteProtocolError("secret",request=request)
            if self.mode=="connect": raise httpx.ConnectError("secret",request=request)
            if self.mode=="upstream_503": return httpx.Response(503,json={"error":{"message":"secret"}},request=request)
            if self.mode=="rate": return httpx.Response(429,json={"error":{"code":"rate_limit_exceeded"}},request=request)
            if self.mode=="invalid": return httpx.Response(200,json={"error":{"message":"secret"}},request=request)
        if json.loads(request.content).get("stream"):
            return httpx.Response(200,content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
                                  headers={"content-type":"text/event-stream"},request=request)
        return httpx.Response(200,json={"choices":[{"message":{"role":"assistant","content":"ok"}}]},request=request)
    async def aclose(self): pass


@pytest.mark.parametrize("stream",[False,True])
@pytest.mark.parametrize("mode,expected,attempts",[
    ("read","execution_uncertain",1),("write","execution_uncertain",1),
    ("protocol","execution_uncertain",1),("upstream_503","execution_uncertain",1),
    ("invalid","invalid_provider_response",1),("connect",None,2),("rate",None,2),
])
def test_policy_end_to_end(tmp_path,monkeypatch,stream,mode,expected,attempts):
    import responses_streaming_entrypoint as streaming
    core=streaming._impl
    monkeypatch.setattr(core,"DB_PATH",tmp_path/"app.db")
    monkeypatch.setattr(core,"CONFIG_PATH",tmp_path/"config.yml")
    core.CONFIG_PATH.write_text("providers: []\ngroups: {}\n")
    core.init_database()
    with sqlite3.connect(core.DB_PATH) as db:
        db.execute("INSERT INTO API_Keys (name,key,created_at) VALUES ('test','test-key','now')")
    config={"providers":[{"name":n,"url":f"http://{n}.local/v1","models":["m"]} for n in ("first","second")],
            "groups":{"test":{"strategy":"fallback","members":[{"provider":n,"model":"m"} for n in ("first","second")]}}}
    fake=FakeProvider(mode)
    core.provider_cooldowns.clear()
    with TestClient(streaming.app) as client:
        monkeypatch.setattr(core,"config_data",config)
        monkeypatch.setattr(core,"http_client",fake)
        response=client.post("/v1/chat/completions",headers={"Authorization":"Bearer test-key"},
                             json={"model":"test","stream":stream,"messages":[{"role":"user","content":"hello"}]})
    assert len(fake.hosts)==attempts
    if expected:
        assert response.status_code==502
        assert response.json()["error"]["code"]==expected
        assert "secret" not in response.text
        with sqlite3.connect(core.DB_PATH) as db:
            row=db.execute("SELECT error FROM Logs ORDER BY id DESC LIMIT 1").fetchone()
            assert ep.stored(row[0]).code==expected
            assert db.execute("SELECT COUNT(*) FROM ProviderAttempts").fetchone()[0]==1
    else:
        assert response.status_code==200
        assert fake.hosts==["first.local","second.local"]


@pytest.mark.parametrize("stream",[False,True])
def test_all_context_preflight_rejections_have_exact_reason(tmp_path,monkeypatch,stream):
    import responses_streaming_entrypoint as streaming
    from simpleai_mcp_tools import _logs, _attempts
    core=streaming._impl
    monkeypatch.setattr(core,"DB_PATH",tmp_path/"app.db")
    monkeypatch.setattr(core,"CONFIG_PATH",tmp_path/"config.yml")
    core.CONFIG_PATH.write_text("providers: []\ngroups: {}\n")
    core.init_database()
    with sqlite3.connect(core.DB_PATH) as db:
        db.execute("INSERT INTO API_Keys (name,key,created_at) VALUES ('test','test-key','now')")
    config={"providers":[{"name":n,"url":f"http://{n}.local/v1","models":["m"],
                           "model_metadata":{"m":{"context_tokens":limit}}}
                          for n,limit in (("first",100),("second",200))],
            "groups":{"hermes-main":{"strategy":"fallback","members":[{"provider":n,"model":"m"} for n in ("first","second")]}}}
    fake=FakeProvider("invalid")
    core.provider_cooldowns.clear()
    with TestClient(streaming.app) as client:
        monkeypatch.setattr(core,"config_data",config)
        monkeypatch.setattr(core,"http_client",fake)
        response=client.post("/v1/chat/completions",headers={"Authorization":"Bearer test-key"},
                             json={"model":"hermes-main","stream":stream,"messages":[{"role":"user","content":"x"*4000}]})
        assert response.status_code==400
        assert response.json()["error"]["code"]=="context_length_exceeded"
        assert response.json()["error"]["limit_tokens"]==200
        assert not fake.hosts
        logs=_logs(core,{"model":"hermes-main","limit":1})
        assert logs[0]["error_category"]=="context_length_exceeded"
        attempts=_attempts(core,{"request_id":logs[0]["request_id"],"limit":10})
        assert len(attempts)==2 and all(a["error_category"]=="context_length_exceeded" for a in attempts)
        assert sorted(a["error_diagnostic"]["limit_tokens"] for a in attempts)==[100,200]


@pytest.mark.parametrize("mode,expected,attempts",[
    ("read","execution_uncertain",1),("bad","invalid_provider_response",1),
    ("connect",None,2),("rate",None,2),("all_rate","rate_limit_exceeded",2),
])
def test_transcription_replay_policy(tmp_path,monkeypatch,mode,expected,attempts):
    import main_impl as core
    import audio_transcriptions  # noqa: F401
    monkeypatch.setattr(core,"DB_PATH",tmp_path/"app.db")
    monkeypatch.setattr(core,"CONFIG_PATH",tmp_path/"config.yml")
    core.CONFIG_PATH.write_text("providers: []\ngroups: {}\n")
    core.init_database()
    with sqlite3.connect(core.DB_PATH) as db:
        db.execute("INSERT INTO API_Keys (name,key,created_at) VALUES ('test','test-key','now')")
    config={"providers":[{"name":n,"url":f"http://{n}.local/v1","api_mode":"openai_audio_transcriptions","models":["m"]}
                          for n in ("first","second")],"groups":{}}
    class SpeechFake:
        def __init__(self): self.hosts=[]
        async def post(self,url,**kwargs):
            req=httpx.Request("POST",url)
            self.hosts.append(req.url.host)
            if mode=="all_rate" or (mode=="rate" and req.url.host=="first.local"):
                return httpx.Response(429,json={"error":{"code":"rate_limit_exceeded"}},
                                      headers={"Retry-After":"60"},request=req)
            if req.url.host=="first.local":
                if mode=="read": raise httpx.ReadTimeout("private",request=req)
                if mode=="connect": raise httpx.ConnectError("private",request=req)
                if mode=="bad": return httpx.Response(200,json={"error":"private"},request=req)
            return httpx.Response(200,json={"text":"ciao"},request=req)
        async def aclose(self): pass
    fake=SpeechFake()
    core.route_counters.clear()
    with TestClient(core.app) as client:
        monkeypatch.setattr(core,"config_data",config)
        monkeypatch.setattr(core,"http_client",fake)
        res=client.post("/v1/audio/transcriptions",headers={"Authorization":"Bearer test-key"},
                        data={"model":"m"},files={"file":("a.webm",b"fake","audio/webm")})
    assert len(fake.hosts)==attempts
    if expected:
        assert res.status_code==(429 if mode=="all_rate" else 502)
        assert res.json()["error"]["code"]==expected
        assert "private" not in res.text
        if mode=="all_rate": assert 58<=int(res.headers["Retry-After"])<=60
    else:
        assert res.status_code==200 and res.json()["text"]=="ciao"


def test_legacy_admin_group_does_not_repeat_uncertain_request(tmp_path,monkeypatch):
    import asyncio
    import main_impl as core
    monkeypatch.setattr(core,"DB_PATH",tmp_path/"app.db")
    core.init_database()
    config={"providers":[{"name":n,"url":f"http://{n}.local/v1","models":["m"]} for n in ("first","second")],
            "groups":{"test":{"strategy":"fallback","members":[{"provider":n,"model":"m"} for n in ("first","second")]}}}
    monkeypatch.setattr(core,"config_data",config)
    hosts=[]
    class Interrupted:
        def stream(self,method,url,**kwargs):
            hosts.append(httpx.URL(url).host)
            raise httpx.ReadTimeout("private")
    monkeypatch.setattr(core,"http_client",Interrupted())
    async def run():
        for routine in (core.test_group_prompt, lambda n,p: core.test_group_model(n,n,p)):
            result=await routine("test","hello")
            assert result["status_code"]==502 and not result["success"]
            assert "not retried" in result["response"]
    asyncio.run(run())
    assert hosts==["first.local","first.local"]
