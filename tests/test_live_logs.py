import os
import subprocess
import sys
from pathlib import Path


def run_isolated_live_test(tmp_path: Path, script: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_live_logs_and_running_requests_are_isolated(tmp_path):
    db_path = tmp_path / "app.db"
    script = f'''
import sqlite3
from pathlib import Path

import main

main.DB_PATH = Path({str(db_path)!r})
main.init_database()

import live_logs_entrypoint as live

with sqlite3.connect(main.DB_PATH) as conn:
    rows = [
        ("first", "2026-01-01T00:00:01"),
        ("second", "2026-01-01T00:00:02"),
        ("third", "2026-01-01T00:00:03"),
    ]
    for prompt, created_at in rows:
        conn.execute(
            """
            INSERT INTO Logs (
                api_key, api_key_name, requested_model, group_name,
                provider_name, provider_model, status_code, started_at,
                first_response_at, ended_at, first_response_ms, total_ms,
                prompt, output, error, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "key", "test", "strix", "strix", "codex", "gpt-5.6-sol",
                200, created_at, created_at, created_at, 10.0, 20.0,
                prompt, "ok", None, created_at,
            ),
        )
    conn.commit()

result = live.list_logs_after_id(after_id=1, limit=100)
assert [row["id"] for row in result["logs"]] == [2, 3]
assert [row["prompt"] for row in result["logs"]] == ["second", "third"]
assert result["latest_id"] == 3
assert result["running"] == []

live._active_provider = lambda payload: ("codex", "gpt-5.6-sol")
request_id = live.start_active_request(
    {{
        "model": "strix",
        "messages": [{{"role": "user", "content": "scan this target"}}],
    }},
    request_id="active-test",
)
assert request_id == "active-test"
running = live.list_active_requests()
assert len(running) == 1
assert running[0]["request_id"] == "active-test"
assert running[0]["running"] is True
assert running[0]["status"] == "running"
assert running[0]["provider_name"] == "codex"
assert running[0]["provider_model"] == "gpt-5.6-sol"
assert "scan this target" in running[0]["prompt"]

response = live.list_logs_after_id(after_id=0, limit=100)
assert [row["request_id"] for row in response["running"]] == ["active-test"]

live.finish_active_request("active-test")
assert live.list_active_requests() == []

assert any(
    getattr(route, "path", None) == "/admin/logs/live"
    for route in live.app.router.routes
)
assert "/admin/logs/live?after_id=" in live._LIVE_LOGS_SCRIPT
assert "credentials: 'same-origin'" in live._LIVE_LOGS_SCRIPT
assert "Running" in live._LIVE_LOGS_SCRIPT
assert "data.running" in live._LIVE_LOGS_SCRIPT
'''
    result = run_isolated_live_test(tmp_path, script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_recovery_migrates_legacy_and_preserves_live_leases(tmp_path):
    db_path = tmp_path / "app.db"
    script = f'''
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import main
main.DB_PATH = Path({str(db_path)!r})
main.init_database()

# Exact pre-lease schema from production, including old and recent markers.
with sqlite3.connect(main.DB_PATH) as conn:
    conn.execute(
        """CREATE TABLE ActiveRequests (
        request_id TEXT PRIMARY KEY, api_key_name TEXT, api_key_hash TEXT,
        requested_model TEXT, provider_name TEXT, provider_model TEXT,
        started_at TEXT NOT NULL, prompt TEXT, created_at TEXT NOT NULL)"""
    )
    old = (datetime.utcnow() - timedelta(days=50)).isoformat()
    recent = datetime.utcnow().isoformat()
    for key, stamp in (("legacy-old", old), ("legacy-recent", recent)):
        conn.execute(
            "INSERT INTO ActiveRequests VALUES(?,?,?,?,?,?,?,?,?)",
            (key, "key", "hash", "model", "provider", "model", stamp, "prompt", stamp)
        )

import live_logs_entrypoint as live
live.init_active_requests_schema()
live.init_active_requests_schema()
live.start_active_request({{"model":"model"}}, request_id="long-healthy")
live.start_active_request({{"model":"model"}}, request_id="abandoned")
live.start_active_request({{"model":"model"}}, request_id="already-logged")
live.start_active_request({{"model":"model"}}, request_id="other-worker")
with main.get_db_connection() as conn:
    conn.execute("UPDATE ActiveRequests SET started_at = ? WHERE request_id = 'long-healthy'", (old,))
    conn.execute("UPDATE ActiveRequests SET lease_expires_at = ? WHERE request_id IN ('abandoned','already-logged')", (time.time()-1,))
    conn.execute("UPDATE ActiveRequests SET lease_expires_at = ? WHERE request_id = 'other-worker'", (time.time()+30,))
main.insert_log(None, "name", "model", "model", "provider", "model",
                200, old, old, old, 1, 2, "prompt", "OK", None,
                request_id="already-logged")
assert live.renew_active_request("other-worker")

# Startup/poll reconciles across owner processes; completed history untouched.
assert live.recover_active_requests() == 3
assert live.recover_active_requests() == 0
data = live.list_logs_after_id()
assert {{r["request_id"] for r in data["running"]}} == {{"legacy-recent", "long-healthy", "other-worker"}}
assert {{r["request_id"] for r in data["recovered"]}} == {{"legacy-old", "abandoned"}}
for row in data["recovered"]:
    assert row["status"] == "tracking_interrupted" and not row["running"]
    assert row["status_code"] is None and row["ended_at"] is None and row["total_ms"] is None
    assert "unknown" in row["error"] and row["recovered_at"]
assert len(data["logs"]) == 1 and data["logs"][0]["request_id"] == "already-logged"
assert data["logs"][0]["status_code"] == 200 and data["logs"][0]["output"] == "OK"
# The real authenticated live endpoint delivers the recovery snapshot.
from fastapi.testclient import TestClient
client = TestClient(live.app)
assert client.get("/admin/logs/live").status_code == 401
response = client.get("/admin/logs/live", auth=(main.ADMIN_USERNAME, main.ADMIN_PASSWORD))
assert response.status_code == 200
assert response.headers["cache-control"] == "no-store"
assert {{row["request_id"] for row in response.json()["recovered"]}} == {{"legacy-old", "abandoned"}}
assert not live.renew_active_request("abandoned")
# Simulated late authoritative result supersedes the recovered marker without duplicate history.
main.insert_log(None, "name", "model", "model", "provider", "model",
                200, old, old, recent, 1, 2, "prompt", "OK", None,
                request_id="abandoned")
assert {{r["request_id"] for r in live.list_logs_after_id()["recovered"]}} == {{"legacy-old"}}
assert live.recover_active_requests() == 0
live.finish_active_request("long-healthy")
live.finish_active_request("other-worker")
assert [r['request_id'] for r in live.list_active_requests()] == ["legacy-recent"]
'''
    result = run_isolated_live_test(tmp_path, script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_asgi_tracking_cleanup_cancellation_timeout_and_long_queue(tmp_path):
    db_path = tmp_path / "app.db"
    script = f'''
import asyncio
import json
import time
from pathlib import Path
import main
main.DB_PATH = Path({str(db_path)!r})
main.init_database()
import live_logs_entrypoint as live
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

app = FastAPI()
app.add_middleware(live.ActiveRequestMiddleware)
@app.post("/v1/chat/completions")
async def chat(request: Request):
    payload = await request.json()
    tracking = getattr(request.state, "active_tracking_id", None)
    if payload.get("background"):
        assert not tracking
        assert not live.list_active_requests()
        return {{"status":"queued"}}
    assert [r["request_id"] for r in live.list_active_requests()] == [tracking]
    request.state.reasoning_request_id = tracking
    request.state.reasoning_sent_effort = "high"
    if payload.get("timeout"):
        return JSONResponse({{"error":"timeout"}}, status_code=504)
    if payload.get("stream"):
        async def chunks():
            assert live.list_active_requests()
            yield b"hello"
            assert live.list_active_requests()
            yield b"world"
        return StreamingResponse(chunks())
    return {{"ok":True}}

with TestClient(app) as client:
    r = client.post("/v1/chat/completions", json={{"model":"a"}}, headers={{"x-simpleai-diagnostics":"reasoning"}})
    assert r.status_code == 200 and r.json() == {{"ok":True}}
    assert len(r.headers["x-request-id"]) == 32 and r.headers["x-simpleai-reasoning-effort"] == "high"
    assert not live.list_active_requests()
    r = client.post("/v1/chat/completions", json={{"model":"a","stream":True}})
    assert r.text == "helloworld" and not live.list_active_requests()
    r = client.post("/v1/chat/completions", json={{"model":"a","timeout": True}})
    assert r.status_code == 504 and not live.list_active_requests()
    r = client.post("/v1/chat/completions", json={{"model":"a","background": True}})
    assert r.json() == {{"status":"queued"}} and not live.list_active_requests()
assert not live.list_recovered_requests()

async def exercise():
    message = {{"type": "http.request", "body": b'{{"model":"a"}}', "more_body":False}}
    async def receive():
        return message
    async def send(message):
        pass
    def scope():
        return {{"type":"http","method":"POST","path":"/v1/chat/completions","headers":[]}}
    live.HEARTBEAT_SECONDS = .01
    live.LEASE_SECONDS = .12

    entered = asyncio.Event()
    async def queued(scope, receive, send):
        assert json.loads((await receive())["body"]) == {{"model":"a"}}
        entered.set()
        await asyncio.sleep(.35)
        assert len(live.list_active_requests()) == 1
        await send({{"type":"http.response.start","status":200,"headers":[]}})
        await send({{"type":"http.response.body","body":b"ok"}})
    await live.ActiveRequestMiddleware(queued)(scope(), receive, send)
    assert not live.list_active_requests()
    assert not live.list_recovered_requests()

    # Cancel before downstream sends response.start: formerly leaked.
    entered.clear()
    task = asyncio.create_task(live.ActiveRequestMiddleware(queued)(scope(), receive, send))
    await entered.wait()
    assert live.list_active_requests()
    task.cancel()
    try:
        await task
        assert False
    except asyncio.CancelledError:
        pass
    assert not live.list_active_requests()
    recovered = live.list_recovered_requests()
    assert len(recovered) == 1 and "cancelled" in recovered[0]["error"]

    # Exception or cancellation while a body is being streamed.
    async def stream_error(scope, receive, send):
        await receive()
        await send({{"type":"http.response.start","status":200,"headers":[]}})
        await send({{"type":"http.response.body","body":b"partial","more_body":True}})
        raise RuntimeError("private upstream error")
    try:
        await live.ActiveRequestMiddleware(stream_error)(scope(), receive, send)
        assert False
    except RuntimeError as err:
        assert str(err) == "private upstream error"
    assert not live.list_active_requests()
    recovered = live.list_recovered_requests()
    assert len(recovered) == 2 and any("exception" in row["error"] for row in recovered)
    assert all("private upstream error" not in row["error"] for row in recovered)

    # A true terminal log must override a tracking cancellation, not duplicate it.
    async def already_logged(scope, receive, send):
        await receive()
        key = scope["state"]["active_tracking_id"]
        main.insert_log(None,"key","a","a","p","m",200,"2026-01-01","2026-01-01",
                        "2026-01-01",1,2,"p","out","stream cancelled",
                        request_id=key,stream_outcome="cancelled")
        raise asyncio.CancelledError
    try:
        await live.ActiveRequestMiddleware(already_logged)(scope(), receive, send)
    except asyncio.CancelledError:
        pass
    assert not live.list_active_requests()
    assert len(live.list_recovered_requests()) == 2
    assert len(main.list_logs()) == 1 and main.list_logs()[0]["stream_outcome"] == "cancelled"

asyncio.run(exercise())
assert "data.recovered" in live._LIVE_LOGS_SCRIPT
assert "tracking_interrupted" in live._LIVE_LOGS_SCRIPT
'''
    result = run_isolated_live_test(tmp_path, script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_partial_preview_is_bounded_throttled_scoped_and_cleaned(tmp_path):
    db_path = tmp_path / "preview.db"
    script = f'''
import asyncio
import json
from pathlib import Path
import main
main.DB_PATH = Path({str(db_path)!r})
main.init_database()
import live_logs_entrypoint as live

def delta(**fields):
    return ("data: " + json.dumps({{"choices":[{{"delta":fields}}]}}, ensure_ascii=False) + "\\r\\n\\r\\n").encode()

a = live.start_active_request({{"model":"a"}})
b = live.start_active_request({{"model":"b"}})
preview = live.AssistantTextPreview()
encoded = delta(content="Prvi č") + delta(reasoning_content="PRIVATE") + delta(tool_calls=[{{"function":{{"arguments":"PRIVATE"}}}}]) + delta(content=" drugi")
for byte in encoded:
    preview.feed(bytes([byte]))
assert preview.text == "Prvi č drugi"
assert live.write_active_preview(a, preview)
assert [r["output"] for r in live.list_active_requests()] == ["", ""]
only_a = {{r["request_id"]:r for r in live.list_active_requests(a)}}
assert only_a[a]["output"] == "Prvi č drugi" and only_a[b]["output"] == ""
assert "PRIVATE" not in repr(only_a)

other = live.AssistantTextPreview()
other.feed(delta(content="x" * (live.PREVIEW_CHARS + 4)))
assert len(other.text) == live.PREVIEW_CHARS and other.truncated
assert live.write_active_preview(b, other)
only_b = {{r["request_id"]:r for r in live.list_active_requests(b)}}
assert only_b[b]["output_truncated"] and not only_b[a]["output"]
calls=[]
original = live.write_active_preview
live.PREVIEW_INTERVAL_SECONDS=.03
def counted(rid, obj):
    calls.append((rid,obj.text))
    return original(rid,obj)
live.write_active_preview=counted
async def check():
    p=live.AssistantTextPreview()
    task=asyncio.create_task(live.flush_active_preview(a,p))
    for _ in range(100):
        p.feed(delta(content="a"))
    await asyncio.sleep(.15)
    assert len(calls)==1 and len(calls[0][1])==100
    p.feed(delta(content="b"))
    await asyncio.sleep(.15)
    assert len(calls)==2 and len(calls[-1][1])==101
    task.cancel()
    await asyncio.gather(task,return_exceptions=True)
asyncio.run(check())
live.finish_active_request(a)
live.finish_active_request(b,"Interrupted test")
with main.get_db_connection() as conn:
    assert not conn.execute("SELECT 1 FROM ActiveRequests WHERE request_id=?",(a,)).fetchone()
    row=conn.execute("SELECT partial_output,partial_truncated FROM ActiveRequests WHERE request_id=?",(b,)).fetchone()
    assert row[0] is None and row[1]==0
assert not live.list_active_requests()
assert live.list_recovered_requests()[0]["output"]==""

# Expiration also clears plaintext even if the request owner died.
c=live.start_active_request({{"model":"c"}})
assert original(c,preview)
with main.get_db_connection() as conn:
    conn.execute("UPDATE ActiveRequests SET lease_expires_at=0 WHERE request_id=?",(c,))
assert live.recover_active_requests()==1
with main.get_db_connection() as conn:
    assert conn.execute("SELECT partial_output FROM ActiveRequests WHERE request_id=?",(c,)).fetchone()[0] is None
'''
    result = run_isolated_live_test(tmp_path, script)
    assert result.returncode == 0, result.stdout + result.stderr
