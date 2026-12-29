"""Actual browser and real production routes with synthetic gated SSE only.

Uses loopback, disposable DB and MockTransport. No external provider calls.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time

import httpx
import uvicorn
from playwright.sync_api import sync_playwright, expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import full_entrypoint
import main_impl as core


AUTH = {"username": "browser-test", "password": "synthetic-test"}


def event(**delta):
    return ("data: " + json.dumps({"choices": [{"delta": delta, "index": 0}]}, ensure_ascii=False) + "\r\n\r\n").encode()


class ControlledStream(httpx.AsyncByteStream):
    def __init__(self, mode):
        self.mode = mode
        self.first = threading.Event()
        self.second = threading.Event()
        self.finish = threading.Event()
        self.closed = threading.Event()
        self.completed = False

    async def wait(self, gate):
        while not gate.is_set():
            await asyncio.sleep(.02)

    async def __aiter__(self):
        yield b": heartbeat\r\n\r\n"
        await self.wait(self.first)
        yield event(reasoning_content="PRIVATE-REASON-" + self.mode)
        yield event(tool_calls=[{"function":{"arguments":"PRIVATE-TOOL-" + self.mode}}])
        # Ensure preview parsing remains correct with fragmented UTF-8/JSON.
        for byte in event(content=self.mode + " č <img src=x onerror=alert(1)>"):
            yield bytes([byte])
        await self.wait(self.second)
        yield event(content=" · second")
        await self.wait(self.finish)
        if self.mode == "interrupted":
            return
        yield event(content=" · final")
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop","index":0}]}\n\n'
        yield b"data: [DONE]\n\n"
        self.completed = True

    async def aclose(self):
        self.closed.set()


def main(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    streams = {}
    with tempfile.TemporaryDirectory(prefix="live-output-synthetic-") as temp_dir:
        core.DB_PATH = Path(temp_dir) / "test.db"
        core.CONFIG_PATH = Path(temp_dir) / "config.yml"
        core.CONFIG_PATH.write_text("providers: []\ngroups: {}\n")
        core.ADMIN_USERNAME, core.ADMIN_PASSWORD = AUTH["username"], AUTH["password"]
        core.config_data = {"providers": [{"name": "mock", "url": "https://mock.example.invalid/v1", "models": ["mock-model"]}],
                            "groups": {"demo": {"strategy": "fallback", "members": [{"provider": "mock", "model": "mock-model"}]}}}
        core.init_database()
        core.provider_cooldowns.clear()
        for i in range(225):
            stamp=f"2026-12-{1+i%28:02d}T12:00:00"
            core.insert_log("synthetic-secret-never-return", "Key A" if i%2 else "Key B", "requested", "group", "synthetic-provider", "actual-model", 200 if i%3 else 500, stamp, stamp, stamp, 10, i, "seed-"+str(i), "answer", None, request_id="seed-"+str(i), request_type=["chat","tts","stt"][i%3])
        with core.get_db_connection() as db:
            db.execute("UPDATE Logs SET created_at=started_at")
            db.execute("INSERT INTO ProviderAttempts(request_id,attempt_no,provider_name,provider_model,status_code,action,created_at,started_at,ended_at,input_tokens,output_tokens,total_tokens) VALUES ('seed-7',1,'synthetic-provider','actual-model',200,'success','2026-12-01','2026-12-01','2026-12-01',5,9,14)")
            db.commit()

        async def handler(request):
            assert request.url.host == "mock.example.invalid"
            payload = json.loads(request.content)
            mode = payload["messages"][-1]["content"]
            assert payload["stream"]
            stream = ControlledStream(mode)
            streams[mode] = stream
            return httpx.Response(200, headers={"content-type":"text/event-stream"}, stream=stream, request=request)

        core.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        listener = socket.socket(); listener.bind(("127.0.0.1", 0)); listener.listen()
        host, port = listener.getsockname()
        base = f"http://{host}:{port}"
        server = uvicorn.Server(uvicorn.Config(full_entrypoint.app, lifespan="off", log_level="critical"))
        worker = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True); worker.start()
        start = time.monotonic()
        while not server.started:
            if time.monotonic()-start > 10:
                raise RuntimeError("Local test server failed to start")
            time.sleep(.02)
        try:
            with sync_playwright() as pw:
                executable = shutil.which("chromium") or shutil.which("chromium-browser")
                browser = pw.chromium.launch(executable_path=executable, headless=True, args=["--no-sandbox"])
                context = browser.new_context(http_credentials=AUTH, viewport={"width":1200,"height":920})
                context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base) else route.abort())
                logs = context.new_page(); chat_a = context.new_page(); chat_b = context.new_page()
                errors=[]
                for page in [logs, chat_a, chat_b]:
                    page.on("pageerror", lambda error: errors.append(str(error)))
                logs.goto(base+"/admin/logs")
                expect(logs.locator("#logPage")).to_have_text("Page 1 of 5",timeout=6000)
                expect(logs.locator("#log-options-api_key_name option")).to_have_count(2)
                assert "synthetic-secret-never-return" not in logs.content()
                logs.locator("[name=type]").select_option("tts")
                logs.locator("[name=api_key_name]").fill("Key A")
                logs.locator("[name=sort]").select_option("duration")
                logs.locator("[name=dir]").select_option("asc")
                logs.locator("#logFilters button[type=submit]").click()
                expect(logs.locator("#recentLogCount")).to_contain_text("38 matching calls",timeout=6000)
                assert all("TTS" in row.inner_text() and "Key A" in row.inner_text() for row in logs.locator("tr[data-log-id]").all())
                logs.locator("#logFilters button[type=reset]").click()
                expect(logs.locator("#logPage")).to_have_text("Page 1 of 5")
                first={r.get_attribute("data-log-id") for r in logs.locator("tr[data-log-id]").all()}
                logs.locator("#logNext").click()
                expect(logs.locator("#logPage")).to_have_text("Page 2 of 5")
                second={r.get_attribute("data-log-id") for r in logs.locator("tr[data-log-id]").all()}
                assert first.isdisjoint(second)
                stamp="2026-12-29T23:59:59"
                core.insert_log("synthetic-secret-never-return","Key A","requested","group","synthetic-provider","actual-model",200,stamp,stamp,stamp,10,5,"new insert","answer",None,request_id="new insert")
                time.sleep(1.7)
                assert second=={r.get_attribute("data-log-id") for r in logs.locator("tr[data-log-id]").all()}
                logs.locator("#logLatest").click()
                expect(logs.locator("#recentLogCount")).to_contain_text("226 matching calls")
                logs.locator("[data-log-sort=total_tokens]").click()
                expect(logs.locator("tr[data-log-id]").first).to_contain_text("5 / 9 / 14")
                logs.locator("#logFilters button[type=reset]").click()
                expect(logs.locator("#logPage")).to_have_text("Page 1 of 5")
                logs.screenshot(path=str(output_dir/"filters.png"))
                print("PASS browser combinations, full history, choices, stable pagination, latest and token-column sort")
                for chat in [chat_a,chat_b]:
                    chat.goto(base+"/admin/playground"); chat.locator("#provider").select_option("group:demo")

                def send(chat, mode):
                    chat.locator("#prompt").fill(mode);chat.locator("#playgroundSubmit").click()
                    row=logs.locator("tr[data-running-id]").filter(has_text=mode)
                    expect(row).to_have_count(1,timeout=6000)
                    assert mode in streams
                    return row.get_attribute("data-running-id")

                def open_row(rid):
                    logs.locator(f'tr[data-running-id="{rid}"]').click()
                    expect(logs.locator("#modalStatus")).to_have_text("Running")
                    expect(logs.locator("#modalMeta")).to_contain_text(rid)

                def close():
                    logs.locator("#closeLogDetails").click()

                def check_scope(rid, other_id=None):
                    data=logs.evaluate("(id)=>fetch('/admin/logs/live?preview_id='+encodeURIComponent(id)).then(r=>r.json())",rid)
                    by={row["request_id"]:row for row in data["running"]}
                    assert by[rid]["output"]
                    if other_id:
                        assert by[other_id]["output"]==""
                    assert not logs.evaluate("fetch('/admin/logs/live').then(r=>r.json()).then(d=>d.running.some(x=>x.output))")
                    return by[rid]["output"]

                logs.locator("[name=state]").select_option("running")
                logs.locator("#logFilters button[type=submit]").click()
                expect(logs.locator("#recentLogCount")).to_contain_text("0 matching calls")
                a=send(chat_a,"Alpha");open_row(a)
                expect(logs.locator("#modalOutput")).to_have_text("-")
                expect(logs.locator("#modalOutputState")).to_contain_text("Waiting")
                assert not streams["Alpha"].completed
                streams["Alpha"].first.set()
                expect(logs.locator("#modalOutput")).to_have_text("Alpha č <img src=x onerror=alert(1)>",timeout=6000)
                expect(logs.locator("#modalOutputState")).to_contain_text("partial")
                assert logs.locator("#modalOutput img").count()==0
                assert "PRIVATE" not in check_scope(a)
                logs.screenshot(path=str(output_dir/"partial.png"))
                streams["Alpha"].second.set()
                expect(logs.locator("#modalOutput")).to_contain_text(" · second",timeout=6000)
                assert not streams["Alpha"].completed

                b=send(chat_b,"Beta");close();open_row(b)
                expect(logs.locator("#modalOutput")).to_have_text("-")
                streams["Beta"].first.set()
                expect(logs.locator("#modalOutput")).to_contain_text("Beta č",timeout=6000)
                assert "Alpha" not in logs.locator("#modalOutput").inner_text()
                assert "PRIVATE" not in check_scope(b,a)
                streams["Alpha"].finish.set()
                expect(logs.locator(f'tr[data-running-id="{a}"]')).to_have_count(0,timeout=6000)
                expect(logs.locator("#modalStatus")).to_have_text("Running")
                expect(logs.locator("#modalMeta")).to_contain_text(b)
                expect(logs.locator("#modalOutput")).to_contain_text("Beta č")
                streams["Beta"].second.set()
                expect(logs.locator("#modalOutput")).to_contain_text(" · second",timeout=6000)
                streams["Beta"].finish.set()
                expect(logs.locator("#modalStatus")).to_contain_text("Success",timeout=6000)
                expect(logs.locator("#modalMeta")).to_contain_text(b)
                expect(logs.locator("#modalOutput")).to_have_text("Beta č <img src=x onerror=alert(1)> · second · final")
                expect(logs.locator("tr[data-log-id]")).to_have_count(0)
                expect(logs.locator(f'tr[data-running-id="{b}"]')).to_have_count(0,timeout=6000)
                assert logs.locator("#modalOutput img").count()==0 and "PRIVATE" not in logs.locator("#modalOutput").inner_text()
                logs.screenshot(path=str(output_dir/"terminal.png"))
                with core.get_db_connection() as db:
                    assert db.execute("SELECT COUNT(*) FROM Logs WHERE request_id IN (?,?)",(a,b)).fetchone()[0]==2
                    assert not db.execute("SELECT 1 FROM ActiveRequests WHERE request_id IN (?,?)",(a,b)).fetchone()
                print("PASS gated output before first text, two independent live snapshots, existing modal terminal replacement, safe HTML")

                close();chat_a.locator("#newChat").click()
                rid=send(chat_a,"cancel");open_row(rid)
                streams["cancel"].first.set()
                expect(logs.locator("#modalOutput")).to_contain_text("cancel č",timeout=6000)
                chat_a.locator("#stopStream").click()
                expect(logs.locator("#modalStatus")).to_contain_text("cancelled",timeout=6000)
                expect(logs.locator("#modalOutput")).to_contain_text("cancel č")
                assert streams["cancel"].closed.wait(3)
                with core.get_db_connection() as db:
                    assert not db.execute("SELECT 1 FROM ActiveRequests WHERE request_id=?",(rid,)).fetchone()
                print("PASS cancellation preserves authoritative logged partial and removes transient state")

                core.provider_cooldowns.clear()
                close();chat_b.locator("#newChat").click()
                rid=send(chat_b,"interrupted");open_row(rid)
                streams["interrupted"].first.set()
                expect(logs.locator("#modalOutput")).to_contain_text("interrupted č",timeout=6000)
                streams["interrupted"].second.set()
                expect(logs.locator("#modalOutput")).to_contain_text(" · second",timeout=6000)
                streams["interrupted"].finish.set()
                expect(logs.locator("#modalStatus")).to_contain_text("interrupted",timeout=6000)
                assert "PRIVATE" not in logs.locator("#modalOutput").inner_text()
                with core.get_db_connection() as db:
                    assert not db.execute("SELECT 1 FROM ActiveRequests WHERE request_id=?",(rid,)).fetchone()
                    row=db.execute("SELECT output,stream_outcome FROM Logs WHERE request_id=?",(rid,)).fetchone()
                    assert row and row[1]=="interrupted" and "PRIVATE" not in (row[0] or "")
                assert httpx.get(base+"/admin/logs/live?preview_id="+rid,timeout=2).status_code==401
                assert httpx.get(base+"/admin/logs/query?type=chat",timeout=2).status_code==401
                assert not errors,errors
                print("PASS interrupted stream cleanup and existing admin authentication")
                browser.close()
        finally:
            for stream in streams.values():
                stream.first.set();stream.second.set();stream.finish.set()
            server.should_exit=True;worker.join(10)
            asyncio.run(core.http_client.aclose())


if __name__=="__main__":
    main(Path(sys.argv[1]) if len(sys.argv)>1 else Path("/tmp/live-output-browser-check"))
