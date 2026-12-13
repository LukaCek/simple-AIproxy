"""Offline regression tests for the remote CPU worker lifecycle."""

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SIMPLEAI_PROXY_URL", "https://example.test")

# The main proxy CI intentionally does not install optional worker dependencies.
# The dedicated compute-worker CI installs them and runs these tests fully.
pytest.importorskip("huggingface_hub")
pytest.importorskip("websockets.asyncio.client")
from worker import agent
import compute_worker_storage as storage


def isolated_worker(tmp_path, monkeypatch, content=b"small deterministic model"):
    if "WORKER_MAX_LOADED_MODELS" not in os.environ:
        monkeypatch.setenv("WORKER_MAX_LOADED_MODELS", "1")
        monkeypatch.setenv("WORKER_MAX_LOADED_MODELS_PINNED", "true")
    models = tmp_path / "models"
    data = tmp_path / "data"
    models.mkdir()
    monkeypatch.setattr(agent, "MODELS", models)
    monkeypatch.setattr(agent, "DATA", data)
    monkeypatch.setattr(agent, "IDENTITY", data / "identity.json")
    fake_catalog = {"test-model": {
        "repo": "test/repo",
        "file": "model.gguf",
        "revision": "pinned-revision",
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "ctx": 4096,
    }}
    monkeypatch.setattr(agent, "CATALOG", fake_catalog)
    monkeypatch.setattr(storage, "CATALOG", fake_catalog)
    return agent.Worker()


class FakeDownloadResponse:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        pass

    def iter_bytes(self, chunk_size):
        assert chunk_size > 0
        yield self.content


class FakeDownloadClient:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def stream(self, method, url):
        assert method == "GET" and "resolve" in url
        return FakeDownloadResponse(self.content)


def mock_model_download(monkeypatch, content):
    monkeypatch.setattr(storage.httpx, "Client", lambda **kwargs: FakeDownloadClient(content))
    monkeypatch.setattr(storage, "hf_hub_url",
                        lambda **kwargs: "https://huggingface.co/test/repo/resolve/pinned-revision/model.gguf")


def test_install_then_delete_reclaims_model_and_legacy_cache(tmp_path, monkeypatch):
    content = b"small deterministic model"
    worker = isolated_worker(tmp_path, monkeypatch, content)
    mock_model_download(monkeypatch, content)

    class Socket:
        def __init__(self):
            self.messages = []

        async def send(self, msg):
            self.messages.append(json.loads(msg))

    async def run():
        sock = Socket()
        await worker.command(sock, {"id": "install-1", "action": "install", "model": "test-model"})
        installed = agent.model_file("test-model")
        assert installed.is_file() and not installed.is_symlink()
        assert installed.read_bytes() == content
        assert sock.messages[0] == {"type": "result", "id": "install-1", "ok": True}
        # Legacy initial installations kept a per-model duplicate HF cache.
        legacy = agent.MODELS / ".hf-cache" / "test-model"
        legacy.mkdir(parents=True)
        (legacy / "blob").write_bytes(content)
        await worker.command(sock, {"id": "delete-1", "action": "delete", "model": "test-model"})
        assert not installed.exists()
        assert not legacy.exists()
        assert sock.messages[-2] == {"type": "result", "id": "delete-1", "ok": True}

    asyncio.run(run())


def test_invalid_model_checksum_is_not_installed(tmp_path, monkeypatch):
    isolated_worker(tmp_path, monkeypatch)
    mock_model_download(monkeypatch, b"tampered model")
    with pytest.raises(RuntimeError, match="SHA256 mismatch"):
        agent.download("test-model")
    assert not agent.model_file("test-model").exists()
    assert not agent.model_file("test-model").with_suffix(".part").exists()


def test_worker_refuses_plaintext_proxy_url(tmp_path, monkeypatch):
    worker = isolated_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "PROXY", "http://example.test")
    with pytest.raises(RuntimeError, match="HTTPS"):
        asyncio.run(worker.run())


def test_published_catalog_pins_revisions_and_integrity():
    import re
    from compute_catalog import CATALOG as published
    assert len(published) >= 4
    for model_id, model in published.items():
        assert re.fullmatch(r"[a-f0-9]{40}", model["revision"]), model_id
        assert re.fullmatch(r"[a-f0-9]{64}", model["sha256"]), model_id
        assert model["size"] > 0, model_id
        assert model["repo"].startswith("unsloth/"), model_id


def test_inference_forwards_tiny_sse_chunks_before_upstream_completes(tmp_path, monkeypatch):
    """SSE must be forwarded immediately, not held until 32768 bytes or EOF."""
    import base64
    from types import SimpleNamespace

    worker = isolated_worker(tmp_path, monkeypatch)
    worker.active = "test-model"
    worker.process = SimpleNamespace(returncode=None)
    release = asyncio.Event()

    class FakeResponse:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self, chunk_size=None):
            assert chunk_size is None, "A fixed chunk size delays small SSE frames"
            yield b'data: {"test":"first"}\n\n'
            await release.wait()
            yield b'data: [DONE]\n\n'

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kwargs: FakeClient())

    class Socket:
        def __init__(self):
            self.messages = asyncio.Queue()

        async def send(self, raw):
            await self.messages.put(json.loads(raw))

    async def run():
        socket = Socket()
        task = asyncio.create_task(worker.inference(
            socket, {
                "id": "stream-1", "model": "test-model",
                "payload": {"stream": True, "messages": [
                    {"role": "user", "content": "Hello"}
                ]},
            }
        ))
        try:
            first = await asyncio.wait_for(socket.messages.get(), 2)
            assert first["type"] == "chunk", first
            assert base64.b64decode(first["body"]) == b'data: {"test":"first"}\n\n'
        finally:
            release.set()
        await asyncio.wait_for(task, 2)
        second = await asyncio.wait_for(socket.messages.get(), 2)
        end = await asyncio.wait_for(socket.messages.get(), 2)
        assert base64.b64decode(second["body"]) == b'data: [DONE]\n\n'
        assert end == {"type": "end", "id": "stream-1", "status": 200}

    asyncio.run(run())


def test_load_defaults_to_reasoning_on(tmp_path, monkeypatch):
    """The llama-server defaults to thinking; the proxy overrides per request."""
    worker = isolated_worker(tmp_path, monkeypatch)
    model = agent.model_file("test-model")
    model.write_bytes(b"small deterministic model")
    monkeypatch.setattr(agent, "REASONING_MODE", "on")
    monkeypatch.setattr(agent, "memory_limit", lambda: 4 * 1024**3)
    monkeypatch.setattr(agent, "memory_available", lambda: 4 * 1024**3)
    commands = []

    class FakeProcess:
        returncode = None

    async def fake_process(*args, **kwargs):
        commands.append(args)
        return FakeProcess()

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return type("Response", (), {"status_code": 200})()

    monkeypatch.setattr(agent.asyncio, "create_subprocess_exec", fake_process)
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kwargs: FakeClient())
    asyncio.run(worker.load("test-model"))
    assert worker.active == "test-model"
    assert commands
    cmd = commands[0]
    assert cmd[cmd.index("--reasoning") + 1] == "on"


def test_benchmark_metrics_never_invents_unreported_speed():
    data = {"timings": {"prompt_n": 100, "prompt_ms": 2000,
                        "predicted_n": 20, "predicted_ms": 4000}}
    result = agent.benchmark_metrics(data, 6.0)
    assert result["prompt_tps"] == 50.0
    assert result["generation_tps"] == 5.0
    assert result["wall_seconds"] == 6.0
    assert "generation_tps" not in agent.benchmark_metrics({"usage": {"completion_tokens": 20}}, 5.0)
    assert "generation_tps" not in agent.benchmark_metrics(
        {"timings": {"predicted_per_second": float("nan")}}, 1.0)


def test_worker_reports_busy_without_inventing_parallel_capacity(tmp_path, monkeypatch):
    worker = isolated_worker(tmp_path, monkeypatch)
    assert worker.status()["busy"] is False
    assert worker.status()["running_tasks"] == 0
    async def check():
        async with worker.lock:
            assert worker.status()["busy"] is True
            assert worker.status()["running_tasks"] == 1
    asyncio.run(check())



def test_local_tui_snapshot_contains_status_not_prompts_or_credentials(tmp_path, monkeypatch):
    from compute_worker_snapshot import STATUS_FILE, read_snapshot

    worker = isolated_worker(tmp_path, monkeypatch)
    worker._activity("generating", "test-model", "inference")
    current = read_snapshot(agent.DATA / STATUS_FILE)
    assert current["phase"] == "generating"
    assert current["current_model"] == "test-model"
    assert current["current_kind"] == "inference"
    assert current["connected"] is False
    assert current["schema"] == 1
    content = (agent.DATA / STATUS_FILE).read_text()
    for secret_field in ("node_secret", "enrollment_token", "api_key", "payload", "messages"):
        assert secret_field not in content
    worker._activity("idle")
    assert read_snapshot(agent.DATA / STATUS_FILE)["current_model"] is None


def test_large_manual_load_fails_before_evicting_working_model(tmp_path, monkeypatch):
    """An impossible 4B model must not erase smaller cached GGUF files."""
    worker = isolated_worker(tmp_path, monkeypatch)
    small = agent.model_file("test-model")
    small.write_bytes(b"small deterministic model")
    monkeypatch.setattr(agent, "memory_limit", lambda: 3 * 1024**3)
    monkeypatch.setattr(agent, "memory_available", lambda: 3 * 1024**3)
    agent.CATALOG["oversized"] = {
        "repo": "test/large", "file": "huge.gguf", "size": 2_740_000_000,
        "sha256": "a" * 64, "ctx": 4096,
    }
    class Socket:
        def __init__(self):
            self.messages = []
        async def send(self, raw):
            self.messages.append(json.loads(raw))

    sock = Socket()
    asyncio.run(worker.command(sock, {"id":"cannot-load", "action":"load", "model":"oversized"}))
    assert small.exists()
    assert sock.messages[0]["type"] == "error"
    assert "RAM limit" in sock.messages[0]["error"]
    assert not (agent.MODELS / "oversized.gguf").exists()


def test_worker_refreshes_local_snapshot_each_second_but_not_wss_telemetry(monkeypatch, tmp_path):
    worker = isolated_worker(tmp_path, monkeypatch)
    publishes = []
    sleeps = []
    monkeypatch.setattr(worker, "_publish_snapshot", lambda: publishes.append(1))

    async def fake_sleep(value):
        sleeps.append(value)
        if len(sleeps) == 3:
            raise TimeoutError("stop the local snapshot loop")

    class Socket:
        def __init__(self):
            self.messages = []
        async def send(self, raw):
            self.messages.append(json.loads(raw))

    monkeypatch.setattr(agent.asyncio, "sleep", fake_sleep)
    sock = Socket()
    with pytest.raises(TimeoutError):
        asyncio.run(worker.heartbeat(sock))
    assert sleeps == [1, 1, 1]
    assert len(publishes) == 3
    assert len(sock.messages) == 1
    assert sock.messages[0]["type"] == "telemetry"


def test_reclaimable_clean_mmap_cache_includes_active_pages(tmp_path):
    # A just-unloaded 2B GGUF often remains in active_file cache, which
    # Linux can reclaim on pressure. Inactive-only gave false 4B failures.
    stat = tmp_path / "memory.stat"
    gib = 1024 ** 3
    stat.write_text(
        "file " + str(3 * gib) + "\n"
        "inactive_file " + str(gib // 4) + "\n"
        "active_file " + str(2 * gib) + "\n"
        "shmem " + str(gib // 2) + "\n"
        "file_dirty " + str(gib // 4) + "\n"
        "file_writeback 0\n"
    )
    assert agent._reclaimable_file_cache(str(stat), "inactive_file") == (
        3 * gib - gib // 2 - gib // 4
    )


def test_reclaimable_file_cache_never_counts_dirty_or_tmpfs(tmp_path):
    stat = tmp_path / "memory.stat"
    stat.write_text("file 1024\nshmem 600\nfile_dirty 300\nfile_writeback 100\ninactive_file 100\n")
    assert agent._reclaimable_file_cache(str(stat), "inactive_file") == 24
    stat.write_text("inactive_file 123\n")
    assert agent._reclaimable_file_cache(str(stat), "inactive_file") == 123



def test_worker_accepts_only_checksum_pinned_remote_catalog_and_persists(tmp_path, monkeypatch):
    from compute_catalog import BUILTIN_CATALOG
    fake = {"test-model": {"name": "Demo", "repo": "test/repo", "file": "demo.gguf",
                           "revision": "a"*40, "size": 21, "sha256": "b"*64, "ctx":4096}}
    worker = isolated_worker(tmp_path, monkeypatch)
    worker.mark_model("test-model", "supported")
    custom = {"custom-1": {"name": "New GGUF", "repo": "owner/repo",
                           "file": "model.gguf", "revision": "c"*40,
                           "size": 100, "sha256": "d"*64, "ctx":4096}}
    catalog = {**BUILTIN_CATALOG, **custom}

    class Ws:
        async def send(self, raw): pass

    async def run():
        await worker.receive_policy(Ws(), {"type":"policy", "revision":2,
                                           "catalog":catalog,"models":[]})
        assert "custom-1" in agent.CATALOG
        assert "test-model" not in worker.capabilities
        assert (agent.DATA / "approved-model-catalog.json").exists()
        if worker.reconcile_task:
            await asyncio.wait_for(worker.reconcile_task, 5)

        bad = {**catalog, "custom-1": {**custom["custom-1"], "revision": "main"}}
        await worker.receive_policy(Ws(), {"type":"policy", "revision":3,
                                           "catalog":bad,"models":[]})
        assert agent.CATALOG["custom-1"]["revision"] == "c"*40
        assert worker.policy_revision == 2, "Malformed catalog must not update policy"

    asyncio.run(run())

    restored = agent.Worker()
    assert "custom-1" in agent.CATALOG
    assert restored.catalog_path.exists()
    assert restored.catalog_path.read_text().find('"node_secret"') < 0


def test_explicit_model_self_test_reports_supported_or_disk_error(tmp_path, monkeypatch):
    worker = isolated_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "memory_limit", lambda: 8 * 1024**3)
    monkeypatch.setattr(agent, "memory_available", lambda: 8 * 1024**3)

    class Ws:
        def __init__(self): self.messages = []
        async def send(self, raw): self.messages.append(json.loads(raw))

    async def fake_unload():
        worker.active = worker.process = None

    async def fake_install(mid):
        return []

    async def fake_load(mid):
        worker.active = mid
        worker.process = type("Proc", (), {"returncode": None})()

    async def fake_benchmark(mid):
        return {"generation_tps": 13.0}

    monkeypatch.setattr(worker, "unload", fake_unload)
    monkeypatch.setattr(worker, "ensure_installed", fake_install)
    monkeypatch.setattr(worker, "load", fake_load)
    monkeypatch.setattr(worker, "benchmark", fake_benchmark)

    async def run():
        ws = Ws()
        await worker.command(ws, {"id":"test-good","model":"test-model","action":"test"})
        assert ws.messages[0]["type"] == "result", ws.messages
        assert worker.capabilities["test-model"]["status"] == "supported"
        assert worker.capabilities["test-model"]["benchmark"]["generation_tps"] == 13.0
        monkeypatch.setattr(agent, "DISK_LIMIT_BYTES", 1)
        await worker.command(ws, {"id":"test-small-disk","model":"test-model","action":"test"})
        assert any(m.get("type")=="error" and "disk" in m.get("error", "").lower()
                   for m in ws.messages), ws.messages
        assert worker.capabilities["test-model"]["status"] == "unsupported"
    asyncio.run(run())


def test_private_worker_diagnostics_survive_restarts_without_secrets(tmp_path, monkeypatch):
    worker = isolated_worker(tmp_path, monkeypatch)
    worker._diag("model_test", "ram_limit", level="error", model="test-model",
                 metrics={"ram_limit_mib": 2048, "model_size_mib": 4035})
    worker._diag("network", agent.error_code(
        "connection failed: https://proxy.example/?token=PRIVATE_SECRET"),
        level="warning")
    source = worker._diag_path.read_text()
    assert "PRIVATE_SECRET" not in source
    assert "https://" not in source
    assert len(worker._diag_pending) == 2
    assert all(record["model"] in ("", "test-model") for record in worker._diag_pending)

    restarted = agent.Worker()
    assert len(restarted._diag_pending) == 2
    assert restarted._diag_seq == worker._diag_seq
    restarted._ack_diag(restarted._diag_pending[0]["seq"])
    assert len(restarted._diag_pending) == 1
    assert len(agent.Worker()._diag_pending) == 1


def test_worker_diagnostic_delivery_only_acks_after_proxy_response(tmp_path, monkeypatch):
    worker = isolated_worker(tmp_path, monkeypatch)
    worker._diag("model_test", "disk_limit", level="warning", model="test-model")
    class Socket:
        def __init__(self): self.messages = []
        async def send(self, payload): self.messages.append(json.loads(payload))

    async def run():
        socket = Socket()
        task = asyncio.create_task(worker._send_diagnostics(socket))
        await asyncio.sleep(0.03)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert len(socket.messages) == 1
        msg = socket.messages[0]
        assert msg["type"] == "diagnostic"
        assert msg["code"] == "disk_limit"
        assert len(worker._diag_pending) == 1  # not acked yet
        worker._ack_diag(msg["seq"])
        assert not worker._diag_pending

    asyncio.run(run())


def test_transient_model_failure_has_bounded_automatic_retry():
    now = 1_900_000_000
    cooldown = agent.MODEL_ERROR_RETRY_SECONDS
    failed = {"status": "error", "tested_at": now}
    assert agent.should_test_model(failed, now=now) is False
    assert agent.should_test_model(failed, now=now + cooldown - 1) is False
    assert agent.should_test_model(failed, now=now + cooldown) is True
    assert agent.should_test_model({"status": "testing"}, now=now) is True
    assert agent.should_test_model({"status": "error"}, now=now) is True
    assert agent.should_test_model({"status": "supported"}, now=now) is False
    assert agent.should_test_model({"status": "unsupported"}, now=now) is False
    assert agent.should_test_model({"status": "unsupported"}, force=True, now=now) is True


def test_wss_update_notice_writes_only_validated_host_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "DATA", tmp_path)
    monkeypatch.setenv("WORKER_BUILD_REVISION", "a" * 40)
    signal = tmp_path / "host-update-request.json"
    assert agent.queue_host_update_notice("a" * 40) is False
    assert not signal.exists()
    for invalid in ("bash -c rm -rf /", "https://example.org/setup.sh", "1234", None,
                    "../../evil", "A" * 40):
        assert agent.queue_host_update_notice(invalid) is False
    assert agent.queue_host_update_notice("b" * 40) is True
    assert json.loads(signal.read_text()) == {"revision": "b" * 40}
    assert signal.stat().st_mode & 0o777 == 0o600
    assert agent.queue_host_update_notice("b" * 40) is True
    assert agent.queue_host_update_notice("c" * 40) is True
    assert json.loads(signal.read_text()) == {"revision": "c" * 40}
    signal.write_text("not-json")
    assert agent.queue_host_update_notice("d" * 40) is True
    assert json.loads(signal.read_text()) == {"revision": "d" * 40}
    signal.write_text("[]")
    assert agent.queue_host_update_notice("e" * 40) is True
    assert json.loads(signal.read_text()) == {"revision": "e" * 40}


def test_host_updater_status_reader_is_bounded_and_never_exposes_raw_log(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "DATA", tmp_path)
    path = tmp_path / "host-updater-status.json"
    now = int(agent.time.time())
    sample = {
        "schema": 1, "reported_at": now,
        "last_check_at": now - 30, "last_success_at": now - 60,
        "last_failure_at": 0, "last_result": "updated",
        "last_error": "none", "last_source": "proxy",
        "listener_active": True, "timer_enabled": True,
        "raw_log": "SECRET_DO_NOT_LEAK",
    }
    path.write_text(json.dumps(sample))
    expected = agent.read_host_updater_status()
    assert expected is not None
    assert expected["last_result"] == "updated"
    assert expected["last_success_at"] == now - 60
    assert "raw_log" not in expected
    assert "SECRET_DO_NOT_LEAK" not in json.dumps(expected)

    for bad in ({"last_result": ["updated"]},
                {"last_error": {"untrusted": "raw"}},
                {"timer_enabled": "enabled"},
                {"last_check_at": -10},
                {"reported_at": now + 100_000}):
        path.write_text(json.dumps({**sample, **bad}))
        assert agent.read_host_updater_status() is None
    path.write_text("bad json")
    assert agent.read_host_updater_status() is None
    path.write_text("x" * 1500)
    assert agent.read_host_updater_status() is None
    path.unlink()
    assert agent.read_host_updater_status() is None


def test_telemetry_reuses_short_lived_disk_accounting_cache(tmp_path, monkeypatch):
    from types import SimpleNamespace
    worker = isolated_worker(tmp_path, monkeypatch)
    counter = [0]
    def count_usage(path):
        counter[0] += 1
        assert path == agent.MODELS
        return 123456
    monkeypatch.setattr(agent, "used_bytes", count_usage)
    worker._usage_cache = (0.0, 0)
    first = worker.status()
    second = worker.status()
    assert first["disk_used_bytes"] == second["disk_used_bytes"] == 123456
    assert counter[0] == 1
    worker._usage_cache = (agent.time.monotonic() - 11, 123456)
    assert worker.status()["disk_used_bytes"] == 123456
    assert counter[0] == 2
    worker.connected = True
    worker._wss = SimpleNamespace(latency=0.021)
    worker._connected_since = int(agent.time.time()) - 25
    status = worker.status()["network"]
    assert status["ping_rtt_ms"] == 21
    assert status["connected_since"] > 0
    assert status["last_disconnect_code"] == "none"


def test_failed_heartbeat_forces_reconnect_with_safe_diagnostic(tmp_path, monkeypatch):
    worker = isolated_worker(tmp_path, monkeypatch)
    seen = []
    class FakeWebSocket:
        latency = 0.018
        async def send(self, payload):
            seen.append(("send", json.loads(payload).get("type")))
        async def recv(self):
            return json.dumps({"type": "auth_ok"})
    class FakeConnection:
        async def __aenter__(self):
            return FakeWebSocket()
        async def __aexit__(self, *args):
            return False
    def fake_connect(*args, **kwargs):
        seen.append(("connect", kwargs))
        return FakeConnection()
    monkeypatch.setattr(agent, "connect", fake_connect)
    async def credentials():
        return {"node_id": "a" * 32, "node_secret": "test-secret"}
    async def broken_heartbeat(ws):
        raise RuntimeError("heartbeat sender failed SECRET_PRIVATE_MESSAGE")
    async def pending(ws):
        await asyncio.Event().wait()
    monkeypatch.setattr(worker, "credentials", credentials)
    monkeypatch.setattr(worker, "heartbeat", broken_heartbeat)
    monkeypatch.setattr(worker, "_send_diagnostics", pending)
    monkeypatch.setattr(worker, "_receive_ws_messages", pending)
    async def scenario():
        disconnected = asyncio.Event()
        original_diag = worker._diag

        def observe_diag(kind, code, **kwargs):
            original_diag(kind, code, **kwargs)
            if kind == "network" and code == "heartbeat_failed":
                disconnected.set()

        monkeypatch.setattr(worker, "_diag", observe_diag)
        task = asyncio.create_task(worker.run())
        try:
            # Synchronize on the actual persisted diagnostic instead of
            # assuming CI filesystem/snapshot operations finish in 150 ms.
            await asyncio.wait_for(disconnected.wait(), timeout=10)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert worker._last_disconnect_code == "heartbeat_failed"
    assert worker._last_disconnect_at > 0
    assert worker._wss is None and worker.connected is False
    assert len(seen) >= 2
    assert next(item[1] for item in seen if item[0] == "connect")["ping_timeout"] == 90
    assert any(item["code"] == "heartbeat_failed" for item in worker._diag_pending)
    assert "SECRET_PRIVATE_MESSAGE" not in worker._diag_path.read_text()



def test_live_slot_counters_are_exact_and_task_scoped():
    from compute_worker_snapshot import active_slot_counter, token_rate
    slots = [{"id_task": 7, "is_processing": True,
              "next_token": {"n_decoded": 21}, "prompt": "must not be returned"}]
    assert active_slot_counter(slots) == (7, 21)
    # Actual pinned server wire format (server-context.cpp, slot.to_json).
    slots[0]["next_token"] = [{"has_next_token": True, "has_new_line": False,
                              "n_remain": -1, "n_decoded": 21}]
    first = active_slot_counter(slots)
    assert first == (7, 21)
    slots[0]["next_token"][0]["n_decoded"] = 31
    second = active_slot_counter(slots)
    assert second == (7, 31)
    assert token_rate((*first, 1.0), (*second, 2.0)) == 10.0
    for invalid in ([], [None], [{"n_decoded": True}],
                    [{"n_decoded": 31}, {"n_decoded": 32}]):
        slots[0]["next_token"] = invalid
        assert active_slot_counter(slots) is None
    assert active_slot_counter([{"id_task": 7, "is_processing": False,
                                 "next_token": {"n_decoded": 21}}]) is None
    assert active_slot_counter([{"id_task": 7, "is_processing": True,
                                 "next_token": {"n_decoded": True}}]) is None
    assert token_rate((7, 21, 1.0), (7, 31, 2.0)) == 10.0
    assert token_rate((7, 21, 1.0), (8, 31, 2.0)) is None
    assert token_rate((7, 21, 1.0), (7, 1, 2.0)) is None
    assert token_rate((7, 0, 1.0), (7, 0, 2.0)) is None



def test_prefetch_local_promotion_and_one_pending_limit(tmp_path,monkeypatch):
    worker=isolated_worker(tmp_path,monkeypatch)
    ws=object()
    worker._prefetch_enabled=True
    worker._prefetch_session=ws
    sent=[]
    started=[]
    gates={cid:asyncio.Event() for cid in ("a"*32,"b"*32,"c"*32,"d"*32)}

    async def send(_ws,msg):
        sent.append(dict(msg))

    async def inference(_ws,cmd):
        cid=cmd["id"]
        started.append(cid)
        await send(_ws,{"type":"started","id":cid})
        await gates[cid].wait()
        worker._prefetch_terminal=True
        await send(_ws,{"type":"end","id":cid,"status":200})

    monkeypatch.setattr(worker,"send",send)
    monkeypatch.setattr(worker,"inference",inference)

    def run(cid,waiting=False):
        return {"type":"run","id":cid,"model":"test-model","payload":{"messages":[]},
                **({"queue_wait_ms":10000} if waiting else {})}

    async def exercise():
        a,b,c,d="a"*32,"b"*32,"c"*32,"d"*32
        try:
            await worker._accept_prefetch(ws,run(a))
            for _ in range(100):
                if started:
                    break
                await asyncio.sleep(.001)
            assert started==[a]
            await worker._accept_prefetch(ws,run(b,True))
            await worker._accept_prefetch(ws,run(b,True))  # duplicate ignored
            await worker._accept_prefetch(ws,run(c,True))
            assert worker._prefetch_next["id"]==b
            assert any(m["id"]==c and m["type"]=="error" for m in sent)
            assert started==[a]
            await worker._cancel_prefetch(ws,b)
            assert worker._prefetch_next is None
            assert sent[-1]=={"type":"cancelled","id":b}
            await worker._accept_prefetch(ws,run(d,True))
            gates[a].set()
            for _ in range(100):
                if len(started)==2:
                    break
                await asyncio.sleep(.001)
            # No additional proxy request was sent to start d.
            assert started==[a,d]
            assert worker._prefetch_next is None
            gates[d].set()
            await asyncio.wait_for(worker._prefetch_driver,1)
            assert worker._prefetch_active is None and not worker.tasks
            assert [m["id"] for m in sent if m["type"]=="accepted"]==[a,b,d]
        finally:
            await worker._stop_prefetch()
    asyncio.run(exercise())


def test_prefetch_cancellation_and_disconnect_never_promote_stale_jobs(tmp_path,monkeypatch):
    worker=isolated_worker(tmp_path,monkeypatch)
    ws=object()
    worker._prefetch_enabled=True
    worker._prefetch_session=ws
    sent=[]
    started=[]
    unloaded=[]
    async def send(_ws,msg):
        sent.append(dict(msg))
    async def inference(_ws,cmd):
        started.append(cmd["id"])
        await send(_ws,{"type":"started","id":cmd["id"]})
        await asyncio.Event().wait()
    async def unload():
        unloaded.append(True)
    monkeypatch.setattr(worker,"send",send)
    monkeypatch.setattr(worker,"inference",inference)
    monkeypatch.setattr(worker,"unload",unload)

    async def exercise():
        a,b,c="a"*32,"b"*32,"c"*32
        def run(cid,waiting=False):
            return {"type":"run","id":cid,"model":"test-model","payload":{},
                    **({"queue_wait_ms":10000} if waiting else {})}
        try:
            await worker._accept_prefetch(ws,run(a))
            for _ in range(100):
                if started:
                    break
                await asyncio.sleep(.001)
            await worker._accept_prefetch(ws,run(b,True))
            await worker._cancel_prefetch(ws,a)
            for _ in range(100):
                if len(started)==2:
                    break
                await asyncio.sleep(.001)
            assert started==[a,b] and unloaded==[True]
            assert sent.index({"type":"cancelled","id":a})<sent.index({"type":"started","id":b})
            await worker._accept_prefetch(ws,run(c,True))
            await worker._stop_prefetch()
            assert started==[a,b]
            assert not worker.tasks and worker._prefetch_active is None and worker._prefetch_next is None
        finally:
            await worker._stop_prefetch()
    asyncio.run(exercise())



class _ResidentProcess:
    def __init__(self):
        self.returncode=None
        self.stopped=0

    def terminate(self):
        self.stopped+=1
        self.returncode=0

    def kill(self):
        self.terminate()

    async def wait(self):
        return self.returncode


def test_runtime_manager_reuses_and_evicts_only_lru():
    from worker.runtime_manager import RuntimeManager
    gib=1024**3
    manager=RuntimeManager(2,18228,lambda:12*gib,lambda:12*gib,lambda:2*gib,lambda:gib//4)
    launched=[]
    async def spawn(port):
        proc=_ResidentProcess()
        launched.append((port,proc))
        return proc
    async def health(runtime):
        assert runtime.alive
    async def capture(proc,mid):
        await asyncio.Event().wait()
    async def load(mid,protected=()):
        return await manager.load(mid,(mid,),gib,2*gib,False,spawn,health,capture,protected)
    async def run():
        a=await load("a")
        b=await load("b")
        assert a.port!=b.port and a.alive and b.alive
        assert await load("a") is a
        c=await load("c",{"a"})
        assert a.alive and c.alive and not b.alive
        assert c.port==b.port
        assert manager.loads==3 and manager.hits==1 and manager.evictions==1
        with pytest.raises(RuntimeError,match="Insufficient RAM"):
            await load("d",{"a","c"})
        assert a.alive and c.alive
        await manager.close()
        assert not manager.entries and all(not p.returncode is None for _,p in launched)
    asyncio.run(run())


def test_runtime_manager_reservation_uses_weight_and_ledger_and_keeps_protected_model():
    from worker.runtime_manager import RuntimeManager
    gib=1024**3
    available=[8*gib]
    manager=RuntimeManager("auto",18228,lambda:8*gib,lambda:available[0],
                           lambda:5*gib,lambda:gib//4)
    async def spawn(port):
        return _ResidentProcess()
    async def health(r): pass
    async def capture(proc,mid): pass
    async def run():
        a=await manager.load("a",("a",),3*gib,4*gib,False,spawn,health,capture)
        # Adjusted available counts resident mmap as reclaimable. Charge it
        # back and reserve headroom; a protected model cannot be evicted.
        available[0]=4*gib
        with pytest.raises(RuntimeError,match="Insufficient RAM"):
            await manager.load("b",("b",),gib,2*gib,False,spawn,health,capture,{"a"})
        assert manager.get("a") is a and a.alive
        with pytest.raises(RuntimeError,match="exceeds"):
            await manager.load("huge",("huge",),gib,8*gib,False,spawn,health,capture)
        assert a.alive
        await manager.close()
    asyncio.run(run())


def test_runtime_start_failure_and_cancel_reap_only_new_process():
    from worker.runtime_manager import RuntimeManager
    gib=1024**3
    manager=RuntimeManager(3,18228,lambda:20*gib,lambda:20*gib,lambda:2*gib,lambda:gib//4)
    processes=[]
    entered=None
    async def spawn(port):
        p=_ResidentProcess()
        processes.append(p)
        return p
    async def capture(proc,mid): pass
    async def health(r):
        if r.model=="bad":
            raise RuntimeError("load failed")
        if r.model=="cancel":
            entered.set()
            await asyncio.Event().wait()
    async def load(mid):
        return await manager.load(mid,(mid,),gib,2*gib,False,spawn,health,capture)
    async def run():
        nonlocal entered
        entered=asyncio.Event()
        a=await load("a")
        with pytest.raises(RuntimeError,match="load failed"):
            await load("bad")
        assert a.alive and processes[-1].returncode is not None
        task=asyncio.create_task(load("cancel"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(manager.entries)==["a"]
        assert a.alive and processes[-1].returncode is not None
        await manager.close()
    asyncio.run(run())


def test_worker_multi_model_routes_to_distinct_ports_and_reuses_resident(tmp_path,monkeypatch):
    from types import SimpleNamespace
    gib=1024**3
    monkeypatch.setenv("WORKER_MAX_LOADED_MODELS","2")
    monkeypatch.setattr(agent,"memory_limit",lambda:20*gib)
    monkeypatch.setattr(agent,"memory_available",lambda:20*gib)
    monkeypatch.setattr(agent,"cgroup_memory_used",lambda:2*gib)
    worker=isolated_worker(tmp_path,monkeypatch)
    agent.CATALOG["second-model"]=dict(agent.CATALOG["test-model"])
    for mid in agent.CATALOG:
        agent.model_file(mid).write_bytes(b"small deterministic model")
    launches=[]
    requests=[]
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def get(self,url):
            return SimpleNamespace(status_code=200)
        def stream(self,method,url,json):
            requests.append((url,json["model"]))
            return Response()
    class Response:
        status_code=200
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def aiter_bytes(self):
            yield b'{"choices":[{"message":{"content":"OK"}}]}'
    async def spawn(*args,**kwargs):
        proc=_ResidentProcess()
        launches.append((args,proc))
        return proc
    async def capture(proc,mid): pass
    async def send(ws,msg): pass
    monkeypatch.setattr(agent.asyncio,"create_subprocess_exec",spawn)
    monkeypatch.setattr(agent.httpx,"AsyncClient",lambda **kwargs:Client())
    monkeypatch.setattr(worker,"_capture_backend_errors",capture)
    monkeypatch.setattr(worker,"send",send)
    async def run():
        await worker.load("test-model")
        await worker.load("second-model")
        assert len(worker.status()["loaded_models"])==2
        for mid in ("test-model","second-model","test-model"):
            await worker.inference(None,{"id":mid,"model":mid,"payload":{"messages":[]}})
        assert len(launches)==2
        assert requests==[
            ("http://127.0.0.1:18228/v1/chat/completions","test-model"),
            ("http://127.0.0.1:18229/v1/chat/completions","second-model"),
            ("http://127.0.0.1:18228/v1/chat/completions","test-model")]
        assert worker.status()["runtime_counts"]["hits"]==3
        await worker.unload("test-model")
        assert launches[1][1].returncode is None and worker._model_ready("second-model")
        await worker.unload()
        assert not worker.status()["loaded_models"]
    asyncio.run(run())


def test_cross_model_prefetch_requires_negotiated_ready_model(tmp_path,monkeypatch):
    monkeypatch.setenv("WORKER_MAX_LOADED_MODELS","2")
    worker=isolated_worker(tmp_path,monkeypatch)
    agent.CATALOG["second-model"]=dict(agent.CATALOG["test-model"])
    ws=object()
    worker._prefetch_enabled=True
    worker._prefetch_session=ws
    sent=[]
    started=[]
    gate=None
    ready={"test-model","second-model"}
    async def send(_,msg): sent.append(dict(msg))
    async def inference(_,cmd):
        started.append((cmd["model"],cmd.get("_prefetch_warm_required",False)))
        if cmd["model"]=="test-model":
            await gate.wait()
    monkeypatch.setattr(worker,"send",send)
    monkeypatch.setattr(worker,"inference",inference)
    monkeypatch.setattr(worker,"_model_ready",lambda mid:mid in ready)
    def command(cid,mid,waiting=False):
        return {"id":cid*32,"model":mid,"payload":{},
                **({"queue_wait_ms":10000} if waiting else {})}
    async def run():
        nonlocal gate
        gate=asyncio.Event()
        try:
            await worker._accept_prefetch(ws,command("a","test-model"))
            await asyncio.sleep(.01)
            await worker._accept_prefetch(ws,command("b","second-model",True))
            assert sent[-1]["type"]=="error" and worker._prefetch_next is None
            worker._runtime_negotiated=True
            ready.remove("second-model")
            await worker._accept_prefetch(ws,command("c","second-model",True))
            assert sent[-1]["type"]=="error" and worker._prefetch_next is None
            ready.add("second-model")
            await worker._accept_prefetch(ws,command("d","second-model",True))
            assert worker._prefetch_next["model"]=="second-model"
            assert worker._prefetch_next["_prefetch_warm_required"] is True
            assert started==[("test-model",False)]
            gate.set()
            await asyncio.wait_for(worker._prefetch_driver,1)
            assert started==[("test-model",False),("second-model",True)]
            assert worker._prefetch_next is None
        finally:
            await worker._stop_prefetch()
    asyncio.run(run())

@pytest.mark.parametrize(("setting", "pinned", "expected"), [
    (None, None, 4), ("auto", None, 4), ("1", None, 4),
    ("1", "true", 1), ("2", None, 2), ("3", None, 3), ("4", None, 4),
])
def test_worker_residency_default_and_legacy_migration(tmp_path, monkeypatch, setting, pinned, expected):
    isolated_worker(tmp_path, monkeypatch)
    if setting is None:
        monkeypatch.delenv("WORKER_MAX_LOADED_MODELS", raising=False)
    else:
        monkeypatch.setenv("WORKER_MAX_LOADED_MODELS", setting)
    if pinned is None:
        monkeypatch.delenv("WORKER_MAX_LOADED_MODELS_PINNED", raising=False)
    else:
        monkeypatch.setenv("WORKER_MAX_LOADED_MODELS_PINNED", pinned)
    worker = agent.Worker()
    assert worker.max_loaded_models == expected
    assert (worker._runtime is not None) == (expected > 1)


def test_smart_preload_worker_checks_local_file_and_never_downloads(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.setenv("WORKER_MAX_LOADED_MODELS", "auto")
    worker = isolated_worker(tmp_path, monkeypatch)
    mid = "test-model"
    worker._runtime_negotiated = True
    worker.policy = {mid}
    worker.capabilities[mid] = {"status": "supported"}
    path = tmp_path / "installed.gguf"
    path.write_bytes(b"verified sample")
    agent.CATALOG[mid].update(ctx=4096, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    monkeypatch.setattr(agent, "model_file", lambda _: path)
    calls, messages = [], []

    async def load(model, file, *, speculative):
        calls.append((model, file, speculative))

    async def send(_, message):
        messages.append(message)

    async def no_install(*_):
        pytest.fail("Speculation cannot download a model")

    monkeypatch.setattr(worker, "_load_multi", load)
    monkeypatch.setattr(worker, "send", send)
    monkeypatch.setattr(worker, "ensure_installed", no_install)
    message = {"id": "test", "model": mid, "action": "smart_preload", "timeout_seconds": 4}

    async def run():
        await worker.command(object(), message)
        assert calls == [(mid, path, True)]
        assert any(msg["type"] == "result" for msg in messages)
        path.write_bytes(b"changed")
        await worker.command(object(), message)
        assert len(calls) == 1
        assert messages[-1]["type"] == "error"

    asyncio.run(run())


@pytest.mark.parametrize("failure",[False,True])
def test_parallel_worker_distinct_models_and_independent_cancellation(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from worker.inference_slots import SlotManager
    worker=isolated_worker(tmp_path,monkeypatch)
    catalog={m:{"ctx":4096} for m in ("a","b","c")}
    monkeypatch.setattr(agent,"CATALOG",catalog)
    worker.policy=list(catalog)
    ready=set(catalog)
    from worker.runtime_manager import RuntimeManager,Runtime
    runtimes={m:Runtime(m,i,(),0,1) for i,m in enumerate(catalog)}
    worker._runtime=RuntimeManager(4,10000,lambda:8*1024**3,lambda:8*1024**3,lambda:0,lambda:0)
    worker._runtime.get=lambda mid,*_:runtimes[mid]
    monkeypatch.setattr(worker,"_runtime_fingerprint",lambda mid:mid)
    monkeypatch.setattr(worker,"_model_ready",lambda mid:mid in ready)
    monkeypatch.setattr(worker,"_sync_runtime",lambda *_:None)
    monkeypatch.setattr(worker,"_parallel_headroom",lambda:4*1024**3)
    monkeypatch.setattr(worker,"_activity",lambda *a,**k:None)
    monkeypatch.setattr(worker,"_diag",lambda *a,**k:None)
    monkeypatch.setattr(worker,"_save_state",lambda:None)

    async def run():
        events={m:asyncio.Event() for m in catalog}
        finish={m:asyncio.Event() for m in catalog}
        unloaded=[]
        messages=[]
        class Socket:
            async def close(self,**kwargs):
                pass
        ws=Socket()
        worker._slots=SlotManager("2",cpu_budget=4,threads_per_run=2)
        worker._parallel_session=ws
        async def send(ws,msg):
            messages.append(msg)
        async def stream(ws,cid,mid,payload,**kwargs):
            events[mid].set()
            await finish[mid].wait()
            if mid=="a" and failure:
                raise RuntimeError("simulated backend failure")
        async def unload(mid):
            unloaded.append(mid)
            ready.discard(mid)
        async def telemetry(ws):
            pass
        monkeypatch.setattr(worker,"send",send)
        monkeypatch.setattr(worker,"_inference_stream",stream)
        monkeypatch.setattr(worker,"unload",unload)
        monkeypatch.setattr(worker,"telemetry",telemetry)
        a,b,c=("a"*32,"b"*32,"c"*32)
        await worker._parallel_admit(ws,{"id":a,"model":"a","payload":{}})
        await worker._parallel_admit(ws,{"id":b,"model":"b","payload":{}})
        await asyncio.wait_for(events["a"].wait(),2)
        await asyncio.wait_for(events["b"].wait(),2)
        await worker._parallel_admit(ws,{"id":c,"model":"c","payload":{},"queue_wait_ms":10000})
        assert worker._slots.pending.id==c
        assert not events["c"].is_set()
        if failure:
            finish["a"].set()
        else:
            assert await worker._parallel_cancel(ws,a)
        await asyncio.wait_for(events["c"].wait(),2)
        assert unloaded==["a"]
        assert set(worker._slots.active)=={b,c}
        assert any(m["id"]==a and m["type"]==("error" if failure else "cancelled") for m in messages if "id" in m)
        finish["b"].set()
        finish["c"].set()
        await asyncio.gather(*list(worker.tasks.values()))
        assert not worker._parallel_busy()
        assert {"type":"end","id":b,"status":200} in messages
        assert {"type":"end","id":c,"status":200} in messages
        await worker._stop_parallel()
    asyncio.run(run())


def test_runtime_admission_plan_is_non_mutating_and_respects_protection():
    from worker.runtime_manager import RuntimeManager,Runtime
    gib=1024**3
    manager=RuntimeManager(2,18228,lambda:8*gib,lambda:6*gib,lambda:2*gib,lambda:gib//4)
    r=Runtime("a",18228,("a",),2*gib,3*gib,process=_ResidentProcess(),ready=True,
              last_used=time.monotonic(),load_seconds=12)
    manager.entries["a"]=r
    assert manager.admission_plan("a",("a",),3*gib,False)["state"]=="warm"
    assert manager.admission_plan("b",("b",),2*gib,False)["state"]=="cold"
    assert manager.admission_plan("b",("b",),5*gib,False,{"a"})["state"]=="blocked"
    plan=manager.admission_plan("b",("b",),5*gib,False)
    assert plan["state"]=="evict" and plan["evictions"]==1 and plan["eviction_cost_ms"]==12000
    assert manager.entries=={"a":r} and r.alive
    assert manager.admission_plan("b",("b",),8*gib,False)["state"]=="blocked"


def test_retention_prefers_recent_frequently_used_expensive_runtime():
    from worker.runtime_manager import RuntimeManager,Runtime
    gib=1024**3
    now=time.monotonic()
    a=Runtime("a",1,("a",),gib,2*gib,last_used=now-10,hits=30,load_seconds=40)
    b=Runtime("b",2,("b",),gib,2*gib,last_used=now-200,hits=1,load_seconds=2)
    assert RuntimeManager._retention(b,now)<RuntimeManager._retention(a,now)


def test_prepared_retract_only_pending_no_active_cancellation(tmp_path,monkeypatch):
    worker=isolated_worker(tmp_path,monkeypatch)
    async def run():
        ws=object()
        worker._prefetch_session=ws
        worker._prefetch_enabled=True
        worker._prepared_negotiated=True
        active={"id":"a"*32,"model":"test-model"}
        pending={"id":"b"*32,"model":"test-model"}
        worker._prefetch_active=active
        worker._prefetch_next=pending
        worker._prefetch_seen[pending["id"]]=None
        events=[]
        async def send(ws,msg):
            events.append(msg)
            await asyncio.sleep(0)
        worker.send=send
        await worker._retract_prepared(ws,active["id"])
        assert events[-1]["type"]=="retract_denied"
        assert worker._prefetch_active is active and not worker._prefetch_cancel
        await worker._retract_prepared(ws,pending["id"])
        assert events[-1]["type"]=="retracted"
        assert worker._prefetch_next is None
        assert pending["id"] in worker._prefetch_seen
        await worker._retract_prepared(ws,pending["id"])
        assert events[-1]["type"]=="retract_denied"
        # Promotion wins: a request in the active slot is never retractable.
        worker._prefetch_active=pending
        await worker._retract_prepared(ws,pending["id"])
        assert events[-1]["type"]=="retract_denied"
        assert worker._prefetch_active is pending and not worker._prefetch_cancel
    asyncio.run(run())


def test_residency_demand_survives_reload_without_changing_ram_limits():
    from worker.runtime_manager import RuntimeManager,Runtime
    manager=RuntimeManager(2,10000,lambda:8*1024**3,lambda:8*1024**3,lambda:0,lambda:0)
    old=Runtime("a",1,("a",),1024**3,2*1024**3)
    for _ in range(10):
        manager.record_use(old)
    replacement=Runtime("a",1,("a",),1024**3,2*1024**3)
    manager.record_use(replacement,hit=False)
    assert replacement.hits==0 and replacement.demand_score>10
    assert manager.hits==10
    assert not manager._fits(9*1024**3,False)


def test_typed_backend_errors_are_sanitized():
    assert agent.Worker._inference_error_code(agent.httpx.ReadTimeout("private prompt"),"backend")=="backend_timeout"
    assert agent.Worker._inference_error_code(agent.httpx.RemoteProtocolError("private response"),"backend")=="backend_transport_error"
    assert agent.Worker._inference_error_code(RuntimeError("llama.cpp HTTP 503"),"backend")=="backend_http_server_error"
    assert agent.Worker._inference_error_code(RuntimeError("Prefetch deadline expired"),"prepare")=="prefetch_expired"


def test_repeated_model_failures_back_off_with_cap():
    now = 123456
    for failures, hours in ((1, 1), (2, 2), (3, 4), (5, 16), (8, 24), (999, 24)):
        previous = {"status": "error", "tested_at": now, "failure_count": failures}
        assert agent.model_retry_delay(previous) == hours * 3600
        assert not agent.should_test_model(previous, now=now + hours * 3600 - 1)
        assert agent.should_test_model(previous, now=now + hours * 3600)
        assert agent.should_test_model(previous, force=True, now=now)
    assert agent.model_retry_delay({"failure_count": "invalid"}) == 3600


@pytest.mark.parametrize(("exit_code", "backend_code", "state", "expected"), [
    (None, None, {"status": "supported"}, "passed"),
    ("backend_cgroup_oom_kill_observed", None, {"status": "error"}, "inconclusive"),
    ("backend_segmentation_fault", None, {"status": "error"}, "failed"),
    ("backend_process_signaled", None, {"status": "error"}, "inconclusive"),
    (None, "backend_out_of_memory", {"status": "error"}, "inconclusive"),
    (None, "backend_unsupported", {"status": "error"}, "failed"),
])
def test_local_update_probe_only_rejects_clear_backend_regressions(
        tmp_path, monkeypatch, exit_code, backend_code, state, expected):
    worker = isolated_worker(tmp_path, monkeypatch)
    mid = "test-model"
    worker.policy = [mid]
    agent.model_file(mid).parent.mkdir(parents=True, exist_ok=True)
    agent.model_file(mid).write_bytes(b"test")
    probe = {"id": "a" * 32, "model": mid, "expires_at": int(time.time()) + 60}
    (agent.DATA / "update-probe-request.json").write_text(json.dumps(probe))
    assert worker._pending_update_probe() == probe
    async def test_model(model):
        assert model == mid
        if exit_code:
            worker._last_backend_exit[mid] = exit_code
        if backend_code:
            worker._last_backend_error[mid] = backend_code
        return state
    async def telemetry(ws):
        pass
    monkeypatch.setattr(worker, "test_model", test_model)
    monkeypatch.setattr(worker, "telemetry", telemetry)
    asyncio.run(worker._run_update_probe(None, probe))
    outcome = json.loads((agent.DATA / "update-probe-result.json").read_text())
    assert outcome["status"] == expected
    assert outcome["id"] == probe["id"]
    assert worker._pending_update_probe() is None

def test_sigill_quarantine_until_backend_revision_changes():
    failed = {"status": "error", "tested_at": 100,
              "failure_reason_code": "backend_illegal_instruction",
              "failure_revision": "a:baseline"}
    assert not agent.should_test_model(failed, now=999999, backend_revision="a:baseline")
    assert not agent.should_test_model(failed, force=True, backend_revision="a:baseline")
    assert agent.should_test_model(failed, now=101, backend_revision="b:baseline")


def test_ram_retry_requires_recovery_and_debounce():
    mib = 1024**2
    failed = {"status": "error", "tested_at": 100, "failure_count": 1,
              "failure_reason_code": "ram_available", "failed_available_bytes": 1000*mib}
    assert not agent.should_test_model(failed, now=10000, available=1100*mib, required=1500*mib)
    assert not agent.should_test_model(failed, now=219, available=1800*mib, required=1500*mib)
    assert agent.should_test_model(failed, now=220, available=1800*mib, required=1500*mib)
    failed["failed_available_bytes"] = 1700*mib
    assert not agent.should_test_model(failed, now=220, available=1800*mib, required=1500*mib)
    assert agent.should_test_model(failed, now=3700, available=1800*mib, required=1500*mib)


def test_small_worker_batch_keeps_catalog_context_unchanged():
    assert agent.model_batch_args(2*1024**3) == ["-b", "128", "-ub", "64"]
    assert agent.model_batch_args(8*1024**3) == []
