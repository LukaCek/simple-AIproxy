"""Optional real-browser smoke check using only synthetic local responses.

Run: pip install playwright; playwright install chromium;
     python tests/playground_browser_check.py [screenshot_directory]
Uses a temporary database, loopback listener and in-process MockTransport.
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


def event(text):
    return ("data: " + json.dumps({"choices": [{"delta": {"content": text}, "index": 0}]}, ensure_ascii=False) + "\r\n\r\n").encode()


class ControlledStream(httpx.AsyncByteStream):
    def __init__(self, mode):
        self.mode = mode
        self.release = threading.Event()
        self.first_release = threading.Event()
        self.reason_release = threading.Event()
        self.closed = threading.Event()
        self.completed = False

    async def __aiter__(self):
        yield b": heartbeat\r\n\r\n"
        if self.mode == "markdown":
            while not self.first_release.is_set():
                await asyncio.sleep(.02)
            yield b'data: {"choices":[{"delta":{"reasoning_content":"Synthetic provider thought"}}]}\n\n'
            while not self.reason_release.is_set():
                await asyncio.sleep(.02)
            yield event("# Heading\n\n- **Bold** and *em*\n- Item\n\n" + "```" + "python\nprint(1)")
            while not self.release.is_set():
                await asyncio.sleep(.02)
            yield event("\n" + "```" + "\n[Safe](https://example.invalid) [Unsafe](javascript:alert) <img src=x onerror=alert(1)>")
            yield b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
            yield b'data: [DONE]\n\n'
            self.completed = True
            return
        encoded = event("Prvi č")
        # Exercise fragmented UTF-8 bytes and SSE delimiters on the wire.
        for byte in encoded:
            yield bytes([byte])
        while not self.release.is_set():
            await asyncio.sleep(.02)
        if self.mode == "error":
            yield b'data: {"error":{"message":"Synthetic stream failure"}}\n\n'
            return
        if self.mode == "incomplete":
            return
        yield event(" drugi")
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop","index":0}]}\n\n'
        yield b"data: [DONE]\n\n"
        self.completed = True

    async def aclose(self):
        self.closed.set()


def main(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    payloads, streams = [], []
    with tempfile.TemporaryDirectory(prefix="playground-synthetic-") as temp_dir:
        core.DB_PATH = Path(temp_dir) / "test.db"
        core.CONFIG_PATH = Path(temp_dir) / "config.yml"
        core.CONFIG_PATH.write_text("providers: []\ngroups: {}\n")
        core.ADMIN_USERNAME, core.ADMIN_PASSWORD = AUTH["username"], AUTH["password"]
        core.config_data = {"providers": [{"name": "mock", "url": "https://mock.example.invalid/v1", "models": ["mock-model"]}],
                            "groups": {"demo": {"strategy": "fallback", "members": [{"provider": "mock", "model": "mock-model"}]}}}
        core.init_database()
        core.provider_cooldowns.clear()

        async def handler(request):
            assert request.url.host == "mock.example.invalid"
            payload = json.loads(request.content)
            payloads.append(payload)
            prompt = payload["messages"][-1]["content"]
            if not payload.get("stream") or prompt == "buffered":
                return httpx.Response(200, json={"choices": [{"message": {"content": "Buffered answer"}, "finish_reason": "stop"}]}, request=request)
            stream = ControlledStream(prompt)
            streams.append(stream)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream, request=request)

        import compute_plane
        from fastapi.responses import Response, StreamingResponse
        local_model="local/qwen35-0.8b-q4"
        local_node={"api_mode":"compute_worker","model":"qwen35-0.8b-q4","name":"local-mock","node_id":"mock","allow_private":True}
        compute_plane.endpoints=lambda model: [local_node] if model==local_model else []
        local_payloads=[]
        async def local_forward(endpoint,payload,**kwargs):
            local_payloads.append(payload)
            if payload.get("stream"):
                async def body():
                    yield event("Local synthetic result")
                    yield b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
                    yield b'data: [DONE]\n\n'
                return StreamingResponse(body(),media_type="text/event-stream")
            return Response(json.dumps({"choices":[{"message":{"content":"Local synthetic result"},"finish_reason":"stop"}]}),media_type="application/json")
        compute_plane.forward_http=local_forward
        compute_plane.forward=local_forward
        core.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        listener = socket.socket(); listener.bind(("127.0.0.1", 0)); listener.listen()
        host, port = listener.getsockname()
        base_url = f"http://{host}:{port}"
        server = uvicorn.Server(uvicorn.Config(full_entrypoint.app, lifespan="off", log_level="critical"))
        worker = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True); worker.start()
        start = time.monotonic()
        while not server.started:
            if time.monotonic()-start > 10: raise RuntimeError("Local test server failed to start")
            time.sleep(.02)
        try:
            with sync_playwright() as pw:
                # Prefer installed Chromium, otherwise the Playwright-managed browser.
                executable = shutil.which("chromium") or shutil.which("chromium-browser")
                browser = pw.chromium.launch(executable_path=executable, headless=True, args=["--no-sandbox"])
                context = browser.new_context(http_credentials=AUTH, viewport={"width": 1100, "height": 860})
                # The existing page references a Tailwind CDN; run completely offline.
                context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base_url) else route.abort())
                page = context.new_page()
                errors=[];page.on("pageerror",lambda error: errors.append(str(error)))
                page.goto(base_url + "/admin/playground")
                page.locator("#provider").select_option("group:demo")
                expect(page.locator("#streamResponse")).to_be_checked()

                def send(prompt):
                    page.locator("#prompt").fill(prompt);page.locator("#playgroundSubmit").click()
                    return page.locator(".pg-message:not(.pg-message-user) .pg-bubble").last

                first = send("first")
                expect(first).to_have_text("Prvi č", timeout=5000)
                assert not streams[-1].completed, "Browser must show a delta before provider completion"
                assert page.locator("#stopStream").is_visible()
                page.screenshot(path=str(output_dir/"partial.png"))
                streams[-1].release.set()
                expect(first).to_have_text("Prvi č drugi")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                expect(page.locator(".pg-meta").last).to_contain_text("Stream · 2 text chunks")
                expect(page.locator(".pg-meta").last).to_contain_text("First text")
                page.screenshot(path=str(output_dir/"complete.png"))
                print("PASS actual browser shows first text before provider released, then second delta")

                partial = send("cancel")
                expect(partial).to_have_text("Prvi č")
                cancel_running=page.evaluate("fetch('/admin/logs/live').then(r=>r.json()).then(d=>d.running)")
                assert len(cancel_running)==1 and cancel_running[0]["api_key_name"]=="Admin Playground"
                cancel_id=cancel_running[0]["request_id"]
                page.locator("#stopStream").click()
                expect(page.locator(".pg-status.bad").last).to_contain_text("Stopped")
                assert streams[-1].closed.wait(3), "User cancellation must close upstream stream"
                assert not streams[-1].completed
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                deadline=time.monotonic()+3
                while time.monotonic()<deadline:
                    if not page.evaluate("fetch('/admin/logs/live').then(r=>r.json()).then(d=>d.running)"):break
                    time.sleep(.05)
                assert not page.evaluate("fetch('/admin/logs/live').then(r=>r.json()).then(d=>d.running)")
                with core.get_db_connection() as db:
                    row=db.execute("SELECT stream_outcome FROM Logs WHERE request_id=?",(cancel_id,)).fetchone()
                    assert row and row[0]=="cancelled"
                print("PASS stop closes synthetic upstream, clears running marker, and preserves partial display")

                # The stopped turn must not enter history. Use the same stream,
                # then send a provider error after its first chunk.
                partial = send("error")
                expect(partial).to_have_text("Prvi č")
                assert payloads[-1]["messages"] == [{"role":"user","content":"first"}, {"role":"assistant","content":"Prvi č drugi"}, {"role":"user","content":"error"}]
                streams[-1].release.set()
                expect(page.locator(".pg-status.bad").last).to_contain_text("Synthetic stream failure")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                print("PASS upstream error is visible and cancelled reply excluded from history")

                # The genuine gateway may impose a short cooldown after the
                # synthetic failure; reset only the test process's ephemeral state.
                core.provider_cooldowns.clear()
                partial = send("incomplete")
                expect(partial).to_have_text("Prvi č")
                streams[-1].release.set()
                expect(page.locator(".pg-status.bad").last).to_contain_text("Partial reply was not added")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                core.provider_cooldowns.clear()
                print("PASS missing terminal frame does not turn partial output into success")

                answer = send("buffered")
                expect(answer).to_have_text("Buffered answer")
                expect(page.locator(".pg-meta").last).to_contain_text("Provider returned a buffered response")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                assert len(payloads[-1]["messages"]) == 3
                print("PASS buffered provider result clearly marked, not animated")

                page.locator("#streamResponse").uncheck()
                answer = send("normal compare")
                expect(answer).to_have_text("Buffered answer")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                expect(page.locator(".pg-meta").last).to_contain_text("Non-streaming")
                assert not payloads[-1].get("stream")
                print("PASS non-streamed comparison mode retains previous working flow")

                page.locator("#streamResponse").check()
                answer = send("markdown")
                def live_logs():
                    return page.evaluate("fetch('/admin/logs/live').then(r=>r.json())")
                deadline=time.monotonic()+5
                while (not streams or streams[-1].mode!="markdown") and time.monotonic()<deadline: time.sleep(.02)
                assert streams[-1].mode=="markdown"
                live=live_logs()
                assert len(live["running"])==1 and live["running"][0]["api_key_name"]=="Admin Playground",live
                tracked=live["running"][0]["request_id"]
                assert not streams[-1].completed
                streams[-1].first_release.set()
                reasoning=page.locator(".pg-thinking").last
                expect(reasoning).to_be_visible()
                assert not reasoning.evaluate("(e)=>e.open")
                reasoning.locator("summary").click()
                expect(reasoning.locator(".pg-thinking-text")).to_have_text("Synthetic provider thought")
                assert not streams[-1].completed and live_logs()["running"][0]["request_id"]==tracked
                streams[-1].reason_release.set()
                expect(answer.locator("h1")).to_have_text("Heading")
                expect(answer.locator("strong")).to_have_text("Bold")
                expect(answer.locator("em")).to_have_text("em")
                expect(answer.locator("pre code")).to_have_text("print(1)")
                streams[-1].release.set()
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                expect(page.locator(".pg-meta").last).to_contain_text("Output token limit reached")
                assert answer.locator("a").count()==1
                assert answer.locator("img").count()==0 and "javascript:alert" in answer.inner_text()
                assert not live_logs()["running"]
                with core.get_db_connection() as db:
                    row=db.execute("SELECT output FROM Logs WHERE request_id=?",(tracked,)).fetchone()
                    assert row and "Synthetic provider thought" not in (row[0] or "")
                assert not errors,errors
                print("PASS live tracking before first output through reasoning, live Markdown/unsafe HTML, length finish, correlated terminal log")

                page.locator("#exactSettings summary").click()
                exact = [{"role": "system", "content": "Teach Italian."}, {"role": "assistant", "content": "Ciao!"}, {"role": "user", "content": "Ciao!"}]
                page.locator("#exactMessages").fill(json.dumps(exact));page.locator("#exactRun").click()
                expect(page.locator("#exactStatus")).to_contain_text("Completed", timeout=10000)
                assert payloads[-1]["messages"] == exact and payloads[-1]["stream"] is False
                print("PASS existing system-role replay unchanged")

                page.set_viewport_size({"width": 412, "height": 915})
                page.locator("#exactSettings summary").click()
                page.locator("#streamResponse").check()
                page.locator("#newChat").click()
                answer = send("mobile")
                expect(answer).to_have_text("Prvi č")
                assert not streams[-1].completed
                streams[-1].release.set()
                expect(answer).to_have_text("Prvi č drugi")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                page.screenshot(path=str(output_dir/"mobile.png"))
                assert not errors, errors
                print("PASS mobile viewport genuine live stream, no browser JS errors")

                page.locator("#newChat").click()
                page.locator("#provider").select_option("compute:local")
                page.locator("#model").select_option(local_model)
                page.locator(".pg-settings summary").first.click()
                expect(page.locator("#output-tokens")).to_be_visible()
                expect(page.locator("#output-tokens")).to_have_value("1024")
                page.locator("#output-tokens").fill("1536")
                answer=send("local stream")
                expect(answer).to_have_text("Local synthetic result")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                assert local_payloads[-1]["max_tokens"]==1536 and local_payloads[-1]["stream"] is True
                expect(page.locator(".pg-debug").last.locator("pre")).to_contain_text('"max_tokens": 1536')
                page.locator("#streamResponse").uncheck()
                page.locator("#output-tokens").fill("2048")
                answer=send("local nonstream")
                expect(answer).to_have_text("Local synthetic result")
                expect(page.locator("#playgroundSubmit")).to_be_enabled()
                assert local_payloads[-1]["max_tokens"]==2048 and local_payloads[-1]["stream"] is False
                expect(page.locator(".pg-debug").last.locator("pre")).to_contain_text('"max_tokens": 2048')
                print("PASS actual local token input reaches both wire paths with matching curl")
                browser.close()
        finally:
            for stream in streams: stream.release.set();stream.first_release.set();stream.reason_release.set()
            server.should_exit=True; worker.join(10)
            asyncio.run(core.http_client.aclose())


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv)>1 else Path("/tmp/playground-browser-check"))
