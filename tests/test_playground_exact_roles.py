"""Exact-role Playground: offline mocked end-to-end route and contract tests."""
from __future__ import annotations

import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

import main_impl as core
import simpleai_mcp as mcp
from playground_messages import MessagesTooLarge, validate_messages

ADMIN = ("admin", "admin")
ACCEPT = "application/json, text/event-stream"
UI_HEADERS = {"Origin": "http://testserver", "X-SimpleAI-Admin-Action": "1"}
MESSAGES = [
    {"role": "system", "content": "Si Lino. Uči italijanščino.  \n"},
    {"role": "assistant", "content": "Ciao! Come stai?"},
    {"role": "user", "content": "Bene."},
    {"role": "assistant", "content": "Bravo!"},
    {"role": "user", "content": "E tu?"},
]


class FakeChat:
    def __init__(self):
        self.payloads = []

    def build_request(self, method, url, json=None, headers=None):
        assert httpx.URL(url).host == "mock.example.invalid"
        return httpx.Request(method, url, json=json, headers=headers)

    async def send(self, request, stream=False):
        assert request.url.host == "mock.example.invalid"
        self.payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "test", "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": "[IT] Sto bene!"}, "finish_reason": "stop"}]},
            request=request)

    async def aclose(self):
        pass


@pytest.fixture
def exact_client(tmp_path, monkeypatch):
    # No actual account/model credential or provider network traffic.
    import simpleai_mcp_oauth as oauth
    monkeypatch.setattr(oauth, "_REGISTER_ATTEMPTS", {})
    mcp.install(core)
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "exact.db")
    monkeypatch.setattr(core, "CONFIG_PATH", tmp_path / "config.yml")
    core.CONFIG_PATH.write_text("providers: []\ngroups: {}\n")
    monkeypatch.setattr(core, "ADMIN_USERNAME", ADMIN[0])
    monkeypatch.setattr(core, "ADMIN_PASSWORD", ADMIN[1])
    core.init_database()
    core.provider_cooldowns.clear()
    fake = FakeChat()
    with TestClient(core.app) as client:
        monkeypatch.setattr(core, "config_data", {
            "providers": [{"name": "mock", "url": "https://mock.example.invalid/v1", "models": ["mock-model"]}],
            "groups": {"PinME": {"strategy": "fallback", "members": [{"provider": "mock", "model": "mock-model"}]}}})
        monkeypatch.setattr(core,"http_client",fake)
        yield client, fake


def key_count():
    with sqlite3.connect(core.DB_PATH) as db:
        return db.execute("SELECT COUNT(*) FROM API_Keys").fetchone()[0]


def issue(client, scope="operate"):
    result = client.post("/admin/api/mcp/tokens", auth=ADMIN,
        headers={"X-SimpleAI-Admin-Action":"1"},json={"name":"Test exact roles","scope":scope,"expires_days":1})
    assert result.status_code==200, result.text
    return result.json()["token"]


def rpc(client, key, method, **params):
    return client.post("/mcp",
        headers={"Authorization":"Bearer "+key,"Accept":ACCEPT},
        json={"jsonrpc":"2.0","id":1,"method":method,"params":params}).json()


def call(client,key,**args):
    return rpc(client,key,"tools/call",name="run_playground",arguments=args)


def test_validate_preserves_every_content_byte_and_initial_assistant():
    good = validate_messages(MESSAGES)
    assert good == MESSAGES
    assert good is not MESSAGES
    assert good[0] is not MESSAGES[0]
    assert validate_messages(MESSAGES[1:]) == MESSAGES[1:]
    # Consecutive learner turns can exist after an interruption.
    assert validate_messages([{"role":"user","content":"Uno"},{"role":"user","content":"Due"}])[-1]["content"]=="Due"


@pytest.mark.parametrize("bad",[
    [], {},
    [{"role":"system","content":"only system"}],
    [{"role":"user","content":"yes"},{"role":"assistant","content":"no"}],
    [{"role":"user","content":"hi"},{"role":"system","content":"late"},{"role":"user","content":"end"}],
    [{"role":"tool","content":"hi"},{"role":"user","content":"end"}],
    [{"role":"developer","content":"hi"},{"role":"user","content":"end"}],
    [{"role":"user","content":[{"type":"text","text":"hi"}]}],
    [{"role":"user","content":"hi","name":"secret"}],
    [{"role":"user","content":"   "}],
    [{"role":"user","content":"\ud800"}],
])
def test_bad_shape(bad):
    with pytest.raises(ValueError):
        validate_messages(bad)


@pytest.mark.parametrize("bad",[
    [{"role":"user","content":"x"} for _ in range(123)],
    [{"role":"user","content":"x"*12001}],
    [{"role":"user","content":"x"*10000} for _ in range(4)],
    [{"role":"user","content":"🟢"*12000} for _ in range(2)],
])
def test_size_guards(bad):
    with pytest.raises(MessagesTooLarge):
        validate_messages(bad)


def test_mcp_exact_reuses_real_normal_group_route_and_drops_temp_key(exact_client):
    client, fake = exact_client
    key = issue(client)
    before = key_count()
    result = call(client,key,model="PinME",messages=MESSAGES,max_tokens=256,confirm=True)
    assert result["result"]["isError"] is False, result
    record=result["result"]["structuredContent"]
    assert record["status_code"]==200, record
    assert record["message_count"]==len(MESSAGES) and record["requested_output_tokens"]==256
    assert record["text"]=="[IT] Sto bene!" and record["text_truncated"] is False
    assert record["provider_name"]=="mock" and record["provider_model"]=="mock-model"
    assert record["request_id"]
    assert len(fake.payloads)==1
    assert fake.payloads[0]["messages"]==MESSAGES
    assert fake.payloads[0]["stream"] is False
    assert record["configured_upstream_minimum_tokens"]==core.MIN_COMPLETION_TOKENS
    assert fake.payloads[0]["max_tokens"]==max(256,core.MIN_COMPLETION_TOKENS)
    assert key_count()==before
    assert "api_key" not in json.dumps(record) and key not in json.dumps(record)


def test_mcp_preserves_ordinary_short_prompt(exact_client):
    client,fake=exact_client
    key=issue(client)
    before=key_count()
    reply=call(client,key,model="PinME",prompt="Ciao",confirm=True)
    assert reply["result"]["structuredContent"]["status_code"]==200,reply
    assert fake.payloads[0]["messages"]==[{"role":"user","content":"Ciao"}]
    assert key_count()==before


@pytest.mark.parametrize("args",[
    {"model":"PinME","confirm":True},
    {"model":"PinME","messages":MESSAGES,"prompt":"extra","confirm":True},
    {"model":"PinME","messages":MESSAGES,"confirm":False},
    {"model":"mock-model","messages":MESSAGES,"confirm":True},
    {"model":"PinME","messages":[{"role":"tool","content":"bad"}],"confirm":True},
    {"model":"PinME","messages":MESSAGES,"max_tokens":257,"confirm":True},
])
def test_mcp_refuses_invalid_request_before_any_key_or_provider_call(exact_client,args):
    client,fake=exact_client
    key=issue(client)
    before=key_count()
    reply=call(client,key,**args)
    assert reply["result"]["isError"] is True,reply
    assert key_count()==before
    assert not fake.payloads


def test_read_only_mcp_cannot_replay(exact_client):
    client,fake=exact_client
    response=call(client,issue(client,"read"),model="PinME",messages=MESSAGES,confirm=True)
    assert "error" in response
    assert not fake.payloads


def test_ui_exact_role_replay_uses_same_bounded_private_path(exact_client):
    client,fake=exact_client
    before=key_count()
    page=client.get("/admin/playground",auth=ADMIN)
    assert page.status_code==200
    assert 'id="exactMessages"' in page.text and 'id="exactRun"' in page.text
    queued=client.post("/admin/playground/exact/run",auth=ADMIN,headers=UI_HEADERS,
        json={"model":"PinME","messages":MESSAGES})
    assert queued.status_code==200,queued.text
    assert '"role": "system"' in queued.json()["curl_command"] and '"stream": false' in queued.json()["curl_command"]
    done=client.get("/admin/playground/jobs/"+queued.json()["job_id"],auth=ADMIN).json()
    assert done["success"] is True,done
    assert done["assistant_text"]=="[IT] Sto bene!"
    assert json.loads(done["result"])["message_count"]==len(MESSAGES)
    assert fake.payloads[0]["messages"]==MESSAGES and len(fake.payloads)==1
    assert key_count()==before


@pytest.mark.parametrize("auth,headers,status",[
    (None, UI_HEADERS,401),
    (ADMIN,{},403),
    (ADMIN,{"Origin":"https://bad.example","X-SimpleAI-Admin-Action":"1"},403),
    (ADMIN,{"Origin":"http://testserver"},403),
])
def test_ui_requires_auth_and_same_origin_explicit_intent(exact_client,auth,headers,status):
    client,fake=exact_client
    r=client.post("/admin/playground/exact/run",auth=auth,headers=headers,
                  json={"model":"PinME","messages":MESSAGES})
    assert r.status_code==status
    assert not fake.payloads


def test_ui_rejects_bad_json_roles_and_oversize(exact_client):
    client,fake=exact_client
    path="/admin/playground/exact/run"
    for payload in [
        {"model":"PinME","messages":[{"role":"tool","content":"x"}]},
        {"model":"mock-model","messages":MESSAGES},
        {"model":"PinME","messages":MESSAGES,"aiproxy_visibility":"public"},
    ]:
        assert client.post(path,auth=ADMIN,headers=UI_HEADERS,json=payload).status_code==400
    assert client.post(path,auth=ADMIN,headers=UI_HEADERS,
        json={"model":"PinME","messages":[{"role":"user","content":"x"*12001}]}).status_code==413
    assert client.post(path,auth=ADMIN,headers=UI_HEADERS,
        json={"model":"PinME","messages":[{"role":"user","content":"x"*100000}]}).status_code==413
    assert not fake.payloads
