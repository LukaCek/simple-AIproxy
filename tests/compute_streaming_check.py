"""Isolated production adapter test; executed in its own pytest process."""
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from fastapi.responses import StreamingResponse
import main_impl as core
from full_entrypoint import app
import compute_plane


def test_true_streaming_production_route(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "proxy.db")
    core.init_database()
    with sqlite3.connect(str(core.DB_PATH)) as db:
        db.execute("INSERT INTO API_Keys(name,key,created_at) VALUES('ci','stream-test','now')")
    monkeypatch.setattr(core, "config_data", {"providers": [], "groups": {}, "model_profiles": {}})
    seen = []

    def fake_nodes(model):
        if model != "local/qwen35-2b-q4":
            return []
        return [{"name": "compute-test", "api_mode": "compute_worker",
                 "node_id": "fake", "model": "qwen35-2b-q4", "allow_private": False}]

    async def fake_forward(endpoint, payload, *, request_id=None, candidates=None,
                           on_selected=None, disconnected=None, queue_timeout=None, allow_prefetch=True):
        assert candidates == [endpoint]
        assert callable(disconnected)
        assert 0 < queue_timeout <= 300 and allow_prefetch
        on_selected(endpoint)
        seen.append((endpoint["model"], payload.get("aiproxy_visibility"), payload["messages"]))
        async def produce():
            yield b'data: {"id":"test","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hello"},"finish_reason":null}]}\n\n'
            yield b'data: [DONE]\n\n'
        return StreamingResponse(produce(), media_type="text/event-stream")

    monkeypatch.setattr(compute_plane, "endpoints", fake_nodes)
    monkeypatch.setattr(compute_plane, "forward", fake_forward)
    request = {"model": "local/qwen35-2b-q4", "stream": True,
               "aiproxy_visibility": "public",
               "messages": [{"role": "user", "content": "Public hello"}]}
    with TestClient(app) as client:
        result = client.post("/v1/chat/completions",
                             headers={"Authorization": "Bearer stream-test"}, json=request)
        assert result.status_code == 200, result.text
        assert "Hello" in result.text and "[DONE]" in result.text
    assert seen == [("qwen35-2b-q4", "public", request["messages"])]
    with sqlite3.connect(str(core.DB_PATH)) as db:
        attempts = db.execute(
            "SELECT action,status_code FROM ProviderAttempts "
            "WHERE requested_model=? ORDER BY id",
            ("local/qwen35-2b-q4",),
        ).fetchall()
        logs = db.execute(
            "SELECT status_code,first_response_ms,total_ms,provider_name,output "
            "FROM Logs WHERE requested_model=? ORDER BY id",
            ("local/qwen35-2b-q4",),
        ).fetchall()
    assert attempts == [("success", 200)]
    assert len(logs) == 1 and logs[0][0] == 200
    assert logs[0][1] is not None
    assert logs[0][2] is not None and logs[0][2] >= logs[0][1]
    assert logs[0][3] == "compute-test"
    assert logs[0][4] == "Hello"


def test_compute_stream_error_is_not_logged_as_success(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "failed-stream.db")
    core.init_database()
    with sqlite3.connect(str(core.DB_PATH)) as db:
        db.execute("INSERT INTO API_Keys(name,key,created_at) VALUES('ci','broken-stream-key','now')")
    monkeypatch.setattr(core, "config_data", {
        "providers": [], "groups": {}, "model_profiles": {},
    })

    def fake_nodes(model):
        if model == "local/qwen35-0.8b-q4":
            return [{"name":"failing-compute", "api_mode":"compute_worker",
                     "node_id":"fake", "model":"qwen35-0.8b-q4",
                     "allow_private":False}]
        return []

    async def fake_forward(endpoint, payload, *, request_id=None, candidates=None,
                           on_selected=None, disconnected=None, queue_timeout=None, allow_prefetch=True):
        assert candidates == [endpoint]
        assert callable(disconnected)
        assert 0 < queue_timeout <= 300 and allow_prefetch
        on_selected(endpoint)
        async def produce():
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise RuntimeError("fake disconnect")
        return StreamingResponse(produce(), media_type="text/event-stream")

    monkeypatch.setattr(compute_plane, "endpoints", fake_nodes)
    monkeypatch.setattr(compute_plane, "forward", fake_forward)
    with TestClient(app) as client:
        result=client.post("/v1/chat/completions",
            headers={"Authorization":"Bearer broken-stream-key"},
            json={"model":"local/qwen35-0.8b-q4","stream":True,
                  "aiproxy_visibility":"public",
                  "messages":[{"role":"user","content":"public test"}]})
        assert result.status_code==200
        assert "partial" in result.text
        assert "[DONE]" not in result.text and "fake disconnect" not in result.text
        errors=[json.loads(line[5:].strip())["error"] for line in result.text.splitlines()
                if line.startswith("data:") and '"error":' in line]
        assert len(errors)==1 and errors[0]["code"]=="unexpected_error"
    with sqlite3.connect(str(core.DB_PATH)) as db:
        attempts = db.execute(
            "SELECT action,status_code FROM ProviderAttempts "
            "WHERE requested_model='local/qwen35-0.8b-q4'",
        ).fetchall()
        logs = db.execute(
            "SELECT status_code,error,output,stream_outcome FROM Logs "
            "WHERE requested_model='local/qwen35-0.8b-q4'",
        ).fetchall()
    # HTTP headers already went out as 200; track stream failure separately.
    assert attempts == [("stream_error", 200)]
    assert len(logs) == 1 and logs[0][0] == 200
    assert logs[0][1] == "Compute stream interrupted"
    assert logs[0][3] == "interrupted"
    # The partial message is retained for diagnosis without marking it success.
    assert logs[0][2] is None or "partial" in logs[0][2]



def test_production_group_preferences_json_and_sse(tmp_path, monkeypatch):
    # Run the same policy regression with full_entrypoint installed, including
    # the actual true-streaming adapter, in this isolated CI process.
    from test_routing_preferences import test_chat_preferences_apply_to_json_and_sse_and_never_replay
    test_chat_preferences_apply_to_json_and_sse_and_never_replay(tmp_path, monkeypatch)
