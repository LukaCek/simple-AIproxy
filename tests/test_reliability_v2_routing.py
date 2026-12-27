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
