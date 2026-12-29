"""Authenticated Playground with synthetic providers only, no live inference."""
from __future__ import annotations

import asyncio
import base64
import json
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient


AUTH = ("test-admin", "test-password")
HEADERS = {"Origin": "http://testserver", "X-SimpleAI-Admin-Action": "1"}
FORM = {"provider": "group:test-group", "model": "test-group", "prompt": "Qui?"}
HISTORY = [{"role": "user", "content": "Ciao"}, {"role": "assistant", "content": "Ciao!"}]


def event(text):
    return ("data: " + json.dumps({"choices": [{"delta": {"content": text}, "index": 0}]}, ensure_ascii=False) + "\r\n\r\n").encode()


class GatedStream(httpx.AsyncByteStream):
    def __init__(self):
        self.release = asyncio.Event()
        self.completed = False
        self.closed = False

    async def __aiter__(self):
        yield event("Prvi č")
        await self.release.wait()
        yield event(" drugi")
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop","index":0}]}\n\n'
        yield b"data: [DONE]\n\n"
        self.completed = True

    async def aclose(self):
        self.closed = True


@pytest.fixture
def setup_stream(tmp_path, monkeypatch):
    import responses_streaming_entrypoint as streaming
    core = streaming._impl
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(core, "ADMIN_USERNAME", AUTH[0])
    monkeypatch.setattr(core, "ADMIN_PASSWORD", AUTH[1])
    monkeypatch.setattr(core, "config_data", {
        "providers": [
            {"name": "first", "url": "https://first.example.invalid/v1", "models": ["test-model"]},
            {"name": "second", "url": "https://second.example.invalid/v1", "models": ["test-model"]},
        ],
        "groups": {"test-group": {"strategy": "fallback", "members": [{"provider": "first", "model": "test-model"}]}}
    })
    core.init_database()
    core.provider_cooldowns.clear()
    core.route_counters.clear()
    return streaming, core


def buffered(req):
    return httpx.Response(200, json={"choices": [{"message": {"content": "All at once"}, "finish_reason": "stop"}]}, request=req)


def test_stream_auth_same_origin_validation_and_exact_provider(setup_stream, monkeypatch):
    streaming, core = setup_stream
    received = []

    async def handler(req):
        received.append((req.url.host, json.loads(req.content)))
        return buffered(req)

    monkeypatch.setattr(core, "http_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client = TestClient(streaming.app)
    assert client.post("/admin/playground/stream", data=FORM, headers=HEADERS).status_code == 401
    assert client.post("/admin/playground/stream", data=FORM, auth=AUTH).status_code == 403
    assert client.post("/admin/playground/stream", data=FORM, auth=AUTH, headers={**HEADERS, "Origin": "http://other.invalid"}).status_code == 403
    assert client.post("/admin/playground/stream", data={**FORM, "model": "bad"}, auth=AUTH, headers=HEADERS).status_code == 400
    assert client.post("/admin/playground/stream", data={**FORM, "history": '[{"role":"assistant","content":"wrong"}]'}, auth=AUTH, headers=HEADERS).status_code == 400
    assert received == []
    page = client.get("/admin/playground", auth=AUTH)
    assert 'id="streamResponse" type="checkbox" checked' in page.text
    response = client.post("/admin/playground/stream", data={**FORM, "provider": "provider:second", "model": "test-model", "history": json.dumps(HISTORY)}, auth=AUTH, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.headers["X-Playground-Delivery"] == "buffered"
    assert response.headers["X-Playground-Provider"] == "second"
    assert response.headers["X-Accel-Buffering"] == "no"
    assert response.json()["choices"][0]["message"]["content"] == "All at once"
    assert len(received) == 1 and received[0][0] == "second.example.invalid"
    sent = received[0][1]
    assert sent["stream"] is True
    assert sent["messages"] == HISTORY + [{"role": "user", "content": FORM["prompt"]}]
    assert not core.list_api_keys()


@pytest.mark.parametrize("cancel", [False, True])
def test_actual_admin_asgi_endpoint_yields_before_provider_completion(setup_stream, monkeypatch, cancel):
    streaming, core = setup_stream

    async def scenario():
        upstream = GatedStream()
        received = []

        async def handler(req):
            received.append(json.loads(req.content))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=upstream, request=req)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock:
            monkeypatch.setattr(core, "http_client", mock)
            post_body = urlencode({**FORM, "history": json.dumps(HISTORY)}).encode()
            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                     "http_version": "1.1", "method": "POST", "scheme": "http",
                     "path": "/admin/playground/stream", "raw_path": b"/admin/playground/stream", "query_string": b"",
                     "root_path": "", "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
                     "headers": [(b"host", b"testserver"), (b"origin", b"http://testserver"),
                                 (b"x-simpleai-admin-action", b"1"), (b"content-type", b"application/x-www-form-urlencoded"),
                                 (b"authorization", b"Basic " + base64.b64encode(":".join(AUTH).encode()))]}
            messages = []
            first = asyncio.Event()
            disconnect = asyncio.Event()
            initial = False

            async def receive():
                nonlocal initial
                if not initial:
                    initial = True
                    return {"type": "http.request", "body": post_body, "more_body": False}
                await disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                messages.append(message)
                if 'Prvi č'.encode() in message.get("body", b""):
                    first.set()

            task = asyncio.create_task(streaming.app(scope, receive, send))
            try:
                await asyncio.wait_for(first.wait(), timeout=3)
                assert not upstream.completed and not task.done()
                assert messages[0]["status"] == 200
                assert dict(messages[0]["headers"])[b"x-playground-delivery"] == b"stream"
                assert received[0]["stream"] is True and received[0]["messages"][:-1] == HISTORY
                assert len(received) == 1
                if cancel:
                    disconnect.set()
                else:
                    upstream.release.set()
                await asyncio.wait_for(task, timeout=3)
                body = b"".join(m.get("body", b"") for m in messages)
                assert (b"[DONE]" in body) is not cancel
                assert upstream.closed
                with core.get_db_connection() as db:
                    row = db.execute("SELECT stream_outcome,api_key_name,provider_name FROM Logs ORDER BY id DESC LIMIT 1").fetchone()
                assert row["stream_outcome"] == ("cancelled" if cancel else "completed")
                assert row["api_key_name"] == "Admin Playground" and row["provider_name"] == "first"
            finally:
                upstream.release.set()
                disconnect.set()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_compute_stream_keeps_private_default_and_image_rejection(setup_stream, monkeypatch):
    import compute_plane
    from fastapi.responses import StreamingResponse
    streaming, core = setup_stream
    model = "local/qwen35-0.8b-q4"
    node = {"api_mode": "compute_worker", "model": "qwen35-0.8b-q4", "name": "untrusted-test",
            "node_id": "test-node", "allow_private": False}
    monkeypatch.setattr(core, "compute_playground_models", lambda: [model])
    monkeypatch.setattr(compute_plane, "endpoints", lambda m: [node] if m == model else [])
    seen = []

    async def compute_forward(endpoint, payload, **kw):
        seen.append(payload)
        async def body():
            yield event("local test")
            yield b"data: [DONE]\n\n"
        return StreamingResponse(body(), media_type="text/event-stream")

    monkeypatch.setattr(compute_plane, "forward_http", compute_forward)
    form = {**FORM, "provider": "compute:local", "model": model}
    client = TestClient(streaming.app)
    response = client.post("/admin/playground/stream", data=form, auth=AUTH, headers=HEADERS)
    assert response.status_code != 200 and not seen
    response = client.post("/admin/playground/stream", data={**form, "aiproxy_visibility": "public"}, auth=AUTH, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert "local test" in response.text and seen[0]["stream"] is True and seen[0]["aiproxy_visibility"] == "public"
    assert seen[0]["max_tokens"] == 1024
    response = client.post("/admin/playground/stream", data=form, files={"image": ("sample.png", b"synthetic", "image/png")}, auth=AUTH, headers=HEADERS)
    assert response.status_code == 400 and len(seen) == 1


def test_validated_local_output_cap_matches_stream_buffered_and_curl(setup_stream, monkeypatch):
    import compute_plane
    from fastapi.responses import Response
    streaming, core = setup_stream
    model = "local/qwen35-0.8b-q4"
    node = {"api_mode": "compute_worker", "model": "qwen35-0.8b-q4", "name": "trusted-test",
            "node_id": "test-node", "allow_private": True}
    monkeypatch.setattr(core, "compute_playground_models", lambda: [model])
    monkeypatch.setattr(compute_plane, "endpoints", lambda m: [node] if m == model else [])
    seen = []
    async def forward(endpoint, payload, **kw):
        seen.append(payload)
        return Response(json.dumps({"choices":[{"message":{"content":"Final"},"finish_reason":"length"}]}), media_type="application/json")
    monkeypatch.setattr(compute_plane, "forward_http", forward)
    monkeypatch.setattr(compute_plane, "forward", forward)
    client = TestClient(streaming.app)
    form = {**FORM, "provider":"compute:local", "model":model, "output_tokens":"1536", "reasoning_effort":"on"}
    response = client.post("/admin/playground/stream", data=form, auth=AUTH, headers=HEADERS)
    assert response.status_code == 200 and seen[-1]["max_tokens"] == 1536 and seen[-1]["stream"] is True
    queued = client.post("/admin/playground/run", data=form, auth=AUTH)
    assert queued.status_code == 200
    assert seen[-1]["max_tokens"] == 1536 and seen[-1]["stream"] is False
    curl = queued.json()["curl_command"]
    assert '"max_tokens": 1536' in curl and '"stream": false' in curl
    assert '"stream": true' in core.build_playground_curl_for_target("compute:local", model, "Hi", output_tokens="1536", stream=True)
    for invalid in ("0", "4096", "999999", "1.5", "-1", "abc"):
        assert client.post("/admin/playground/stream", data={**form,"output_tokens":invalid}, auth=AUTH, headers=HEADERS).status_code == 422
        assert client.post("/admin/playground/run", data={**form,"output_tokens":invalid}, auth=AUTH).status_code == 422
    assert len(seen) == 2


def test_explicit_responses_reasoning_and_token_limit_not_reconstructed():
    import responses_streaming_entrypoint as streaming
    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            for event in [
                {"type":"response.reasoning_text.delta","delta":"Provider thought"},
                {"type":"response.reasoning_summary_text.delta","delta":"Provider summary"},
                {"type":"response.output_text.delta","delta":"Final"},
                {"type":"response.incomplete","response":{"incomplete_details":{"reason":"max_output_tokens"}}},
            ]:
                yield ("data: "+json.dumps(event)+"\n\n").encode()
    async def run(show):
        response=httpx.Response(200, stream=Events())
        return b"".join([part async for part in streaming.responses_to_chat_sse(response,"mock",show_playground_reasoning=show)])
    shown=asyncio.run(run(True))
    assert b'"reasoning_content": "Provider thought"' in shown and b'"reasoning_summary": "Provider summary"' in shown
    assert b'"content": "Final"' in shown and b'"finish_reason": "length"' in shown
    hidden=asyncio.run(run(False))
    assert b"Provider thought" not in hidden and b"Provider summary" not in hidden and b'"content": "Final"' in hidden
