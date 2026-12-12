"""End-to-end control-plane tests without real model downloads or CPU inference."""
import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
import pytest

ADMIN = ("admin", "admin")


def fixture_client(tmp_path, monkeypatch):
    import main_impl as core
    import compute_plane
    compute_plane.install(core.app)
    app = core.app
    db = tmp_path / "proxy.db"
    monkeypatch.setattr(core, "DB_PATH", db)
    monkeypatch.setattr(core, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(core, "ADMIN_PASSWORD", "admin")
    core.init_database()
    with sqlite3.connect(str(db)) as conn:
        conn.execute("INSERT INTO API_Keys(name, key, created_at) VALUES('test', 'local-test-key','now')")
    monkeypatch.setattr(core, "config_data", {"providers": [], "groups": {}, "model_profiles": {}})
    return TestClient(app)


def enroll_node(client):
    token_result = client.post("/admin/api/compute/enrollments", auth=ADMIN, headers={"X-SimpleAI-Admin-Action":"1"})
    assert token_result.status_code == 200, token_result.text
    token = token_result.json()["token"]
    registered = client.post("/compute/enroll", json={"token": token, "name": "friend-pc"})
    assert registered.status_code == 200, registered.text
    assert client.post("/compute/enroll", json={"token": token}).status_code == 401
    return registered.json()


def test_enrollment_and_revocation(tmp_path, monkeypatch):
    import compute_plane
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node = identity["node_id"]
        listed = client.get("/admin/api/compute/nodes", auth=ADMIN, headers={"X-SimpleAI-Admin-Action":"1"}).json()["nodes"]
        assert listed[0]["id"] == node
        assert listed[0]["allow_private"] is False
        assert listed[0]["online"] is False
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json({"type": "telemetry", "hardware": {"arch": "aarch64", "cpus": 4},
                          "models": {"installed": ["qwen35-4b-q4"], "active": "qwen35-4b-q4", "ready": True}})
            import time
            for _ in range(30):
                if compute_plane.endpoints("local/qwen35-4b-q4"):
                    break
                time.sleep(0.02)
            assert compute_plane.endpoints("local/qwen35-4b-q4")
            row = client.get("/admin/api/compute/nodes", auth=ADMIN, headers={"X-SimpleAI-Admin-Action":"1"}).json()["nodes"][0]
            assert row["allow_private"] is False
            assert row["online"] is True
            assert row["hardware"]["arch"] == "aarch64"
            assert client.post(f"/admin/api/compute/nodes/{node}/revoke", auth=ADMIN, headers={"X-SimpleAI-Admin-Action":"1"}).status_code == 200
        assert compute_plane.endpoints("local/qwen35-4b-q4") == []


def test_private_is_not_routed_to_untrusted_node(tmp_path, monkeypatch):
    import compute_plane
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json({"type": "telemetry", "hardware": {"arch": "x86_64"},
                          "models": {"active": "qwen35-4b-q4", "ready": True}})
            import time
            for _ in range(30):
                if compute_plane.endpoints("local/qwen35-4b-q4"):
                    break
                time.sleep(0.02)
            body = {"model": "local/qwen35-4b-q4",
                    "messages": [{"role": "user", "content": "secret prompt"}]}
            result = client.post("/v1/chat/completions",
                                 json=body, headers={"Authorization": "Bearer local-test-key"})
            assert result.status_code in (403, 502)
            assert "not trusted" in result.text.lower()

            # Public data explicitly permits the use of friend's node.
            with ThreadPoolExecutor(max_workers=1) as executor:
                call = executor.submit(
                    client.post, "/v1/chat/completions",
                    json={**body, "aiproxy_visibility": "public", "think": False},
                    headers={"Authorization": "Bearer local-test-key"},
                )
                run = ws.receive_json()
                assert run["type"] == "run"
                assert run["payload"].get("aiproxy_visibility") is None
                assert run["payload"].get("think") is None
                assert run["payload"]["chat_template_kwargs"]["enable_thinking"] is False
                assert run["payload"]["messages"][0]["content"] == "secret prompt"
                reply = {"id": "fake", "object": "chat.completion", "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]}
                ws.send_json({"type": "chunk", "id": run["id"],
                              "body": base64.b64encode(json.dumps(reply).encode()).decode()})
                ws.send_json({"type": "end", "id": run["id"], "status": 200})
                result = call.result(timeout=10)
            assert result.status_code == 200
            assert result.json()["choices"][0]["message"]["content"] == "OK"
            import main_impl as core
            with sqlite3.connect(str(core.DB_PATH)) as db:
                record = db.execute(
                    "SELECT status_code,output FROM Logs "
                    "WHERE requested_model='local/qwen35-4b-q4' AND status_code=200 "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
            assert record == (200, "OK")


def test_catalog_rejects_unknown_model(tmp_path, monkeypatch):
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        result = client.post(
            f"/admin/api/compute/nodes/{identity['node_id']}/operations",
            auth=ADMIN, headers={"X-SimpleAI-Admin-Action":"1"},
            json={"action": "install", "model": "not-in-catalog"},
        )
        assert result.status_code == 400
        assert client.post(
            f"/admin/api/compute/nodes/{identity['node_id']}/trust",
            auth=ADMIN, headers={"X-SimpleAI-Admin-Action": "1"}, json={"allow_private": "yes"},
        ).status_code == 400


def test_trust_revocation_blocks_stale_routed_endpoint(tmp_path, monkeypatch):
    """Queued/routed endpoint snapshots must never bypass a later admin decision."""
    import asyncio
    import time
    from fastapi import HTTPException
    import compute_plane

    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node = identity["node_id"]
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json({"type": "telemetry", "hardware": {"arch": "x86_64"},
                          "models": {"active": "qwen35-2b-q4", "ready": True}})
            for _ in range(40):
                if compute_plane.endpoints("local/qwen35-2b-q4"):
                    break
                time.sleep(0.025)
            assert compute_plane.endpoints("local/qwen35-2b-q4")
            response = client.post(f"/admin/api/compute/nodes/{node}/trust",
                                   auth=ADMIN, headers={"X-SimpleAI-Admin-Action": "1"},
                                   json={"allow_private": True})
            assert response.status_code == 200
            stale_trusted = compute_plane.endpoints("local/qwen35-2b-q4")[0]
            assert stale_trusted["allow_private"] is True

            response = client.post(f"/admin/api/compute/nodes/{node}/trust",
                                   auth=ADMIN, headers={"X-SimpleAI-Admin-Action": "1"},
                                   json={"allow_private": False})
            assert response.status_code == 200
            try:
                asyncio.run(compute_plane.forward(stale_trusted, {"messages": [{"role": "user", "content": "private"}]}))
                assert False, "Private request unexpectedly reached revoked trust"
            except HTTPException as exc:
                assert exc.status_code == 403 and "not trusted" in exc.detail

            response = client.post(f"/admin/api/compute/nodes/{node}/revoke",
                                   auth=ADMIN, headers={"X-SimpleAI-Admin-Action": "1"})
            assert response.status_code == 200
            try:
                asyncio.run(compute_plane.forward(stale_trusted, {
                    "aiproxy_visibility": "public", "messages": [{"role": "user", "content": "public"}]
                }))
                assert False, "Revoked node unexpectedly received a public request"
            except HTTPException as exc:
                assert exc.status_code == 403 and "revoked" in exc.detail


def test_untrusted_telemetry_cannot_crash_dashboard(tmp_path, monkeypatch):
    import time
    import compute_plane
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json({
                "type": "telemetry",
                "hardware": {"arch": "x86_64", "memory_limit_bytes": "nonsense",
                             "memory_available_bytes": None, "disk_free_bytes": True},
                "models": {"active": "qwen35-2b-q4", "ready": False, "installed": "not-a-list"},
            })
            for _ in range(40):
                data = client.get("/admin/api/compute/nodes", auth=ADMIN).json()["nodes"]
                if data[0]["hardware"].get("arch") == "x86_64":
                    break
                time.sleep(0.025)
            assert data[0]["hardware"]["memory_limit_bytes"] == 0
            assert data[0]["models"]["installed"] == []
            rec = client.get(
                f"/admin/api/compute/nodes/{identity['node_id']}/recommendations", auth=ADMIN
            )
            assert rec.status_code == 200, rec.text
            assert rec.json()["models"]["qwen35-2b-q4"]["grade"] == "unknown"
            html = client.get("/admin/compute-nodes", auth=ADMIN)
            assert html.status_code == 200, html.text


def test_real_wss_sse_chunk_passthrough(tmp_path, monkeypatch):
    """Public SSE traffic crosses the actual proxy websocket, byte-for-byte."""
    import time
    import compute_plane

    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json({"type": "telemetry", "hardware": {"arch": "x86_64"},
                          "models": {"active": "qwen35-0.8b-q4", "ready": True}})
            for _ in range(50):
                if compute_plane.endpoints("local/qwen35-0.8b-q4"):
                    break
                time.sleep(0.02)
            assert compute_plane.endpoints("local/qwen35-0.8b-q4")
            expected = (
                b'data: {"id":"stream","choices":[{"index":0,"delta":{"content":"Hello"}}]}'
                + bytes((10, 10)) + b'data: [DONE]' + bytes((10, 10))
            )
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(
                    client.post, "/v1/chat/completions",
                    json={"model": "local/qwen35-0.8b-q4", "stream": True,
                          "aiproxy_visibility": "public",
                          "messages": [{"role": "user", "content": "Public hello"}]},
                    headers={"Authorization": "Bearer local-test-key"},
                )
                run = ws.receive_json()
                assert run["type"] == "run"
                assert run["payload"]["stream"] is True
                assert "aiproxy_visibility" not in run["payload"]
                for part in (expected[:19], expected[19:]):
                    ws.send_json({"type": "chunk", "id": run["id"],
                                  "body": base64.b64encode(part).decode()})
                ws.send_json({"type": "end", "id": run["id"], "status": 200})
                result = future.result(timeout=15)
            assert result.status_code == 200, result.text
            assert result.content == expected
            assert identity["node_id"] not in compute_plane._reservations
            assert compute_plane.endpoints("local/qwen35-0.8b-q4")[0]["model_metadata"]["context_tokens"] == 4096


def test_streaming_consent_is_rechecked_at_first_byte(tmp_path, monkeypatch):
    """No private prompt leaves the server after consent is removed."""
    import asyncio
    from fastapi import HTTPException
    import compute_plane

    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node = identity["node_id"]
        response = client.post(
            f"/admin/api/compute/nodes/{node}/trust", auth=ADMIN,
            headers={"X-SimpleAI-Admin-Action": "1"}, json={"allow_private": True})
        assert response.status_code == 200
        candidate = {"node_id": node, "model": "qwen35-0.8b-q4", "allow_private": True}
        monkeypatch.setitem(compute_plane._connections, node,
                            compute_plane.NodeConnection(ws=None, node_id=node))

        async def exercise():
            def revoke_after_reservation(_):
                denied = client.post(
                    f"/admin/api/compute/nodes/{node}/trust", auth=ADMIN,
                    headers={"X-SimpleAI-Admin-Action": "1"},
                    json={"allow_private": False},
                )
                assert denied.status_code == 200
            try:
                await compute_plane.forward(candidate, {
                    "stream": True, "messages": [{"role": "user", "content": "secret"}]
                },on_selected=revoke_after_reservation)
            except HTTPException as exc:
                assert exc.status_code == 403 and "not trusted" in exc.detail
            else:
                assert False, "Streaming sent a prompt after private permission was removed"

        asyncio.run(exercise())


def test_local_cpu_worker_respects_small_token_limit():
    import main_impl as core

    original = {"max_tokens": 64, "stream": True}
    local = core.prepare_provider_chat_payload(
        original, {"api_mode": "compute_worker"}, "qwen35-0.8b-q4"
    )
    assert local["max_tokens"] == 64, "Never inflate CPU worker's short test"
    upstream = core.prepare_provider_chat_payload(
        original, {"api_mode": "openai_chat_completions"}, "other-model"
    )
    assert upstream["max_tokens"] == core.MIN_COMPLETION_TOKENS
    assert original["max_tokens"] == 64


def test_proxy_thinking_defaults_on_and_explicit_override():
    """Every thinking request has a budget and reserves response tokens."""
    import compute_plane
    from fastapi import HTTPException
    import pytest

    body = {"messages": [{"role": "user", "content": "Hello"}],
            "stream": True, "max_tokens": 512}
    original = body.copy()
    implicit = compute_plane.prepare_worker_thinking(body)
    assert implicit["reasoning_budget_tokens"] == 128
    assert implicit["max_tokens"] == 512
    assert implicit is not body
    assert body == original

    explicit_on = compute_plane.prepare_worker_thinking({**body, "think": True})
    explicit_off = compute_plane.prepare_worker_thinking({**body, "think": False})
    assert explicit_on["chat_template_kwargs"]["enable_thinking"] is True
    assert explicit_on["reasoning_budget_tokens"] == 128
    assert explicit_off["chat_template_kwargs"]["enable_thinking"] is False
    assert "reasoning_budget_tokens" not in explicit_off
    assert "think" not in explicit_on and "think" not in explicit_off

    # No max_tokens: still apply a bounded default so CPU requests do not spin.
    assert compute_plane.prepare_worker_thinking({"messages": []})[
        "reasoning_budget_tokens"] == 192

    # Explicit settings win over template defaults without restarting llama.cpp.
    priority = compute_plane.prepare_worker_thinking({
        **body, "think": False, "chat_template_kwargs": {"enable_thinking": True, "foo": 1},
    })
    assert priority["chat_template_kwargs"] == {"enable_thinking": False, "foo": 1}

    assert compute_plane.prepare_worker_thinking({
        **body, "think": True,
        "chat_template_kwargs": {"enable_thinking": False}
    })["reasoning_budget_tokens"] == 128
    assert "reasoning_budget_tokens" not in compute_plane.prepare_worker_thinking({
        **body, "chat_template_kwargs": {"enable_thinking": False}
    })

    assert compute_plane.prepare_worker_thinking({
        **body, "think": True, "reasoning_budget_tokens": 96,
    })["reasoning_budget_tokens"] == 96
    assert compute_plane.prepare_worker_thinking({
        **body, "thinking_budget_tokens": 120,
    })["reasoning_budget_tokens"] == 120
    assert compute_plane.prepare_worker_thinking({
        **body, "max_tokens": 96,
    })["reasoning_budget_tokens"] == 24
    assert compute_plane.prepare_worker_thinking({
        **body, "max_tokens": 2000,
    })["reasoning_budget_tokens"] == 256

    # OpenAI reasoning_effort=none is supported by pinned llama.cpp.
    assert "reasoning_budget_tokens" not in compute_plane.prepare_worker_thinking({
        **body, "reasoning_effort": "none",
    })

    for invalid in (None, "false", 0, 1, [], {}):
        with pytest.raises(HTTPException) as err:
            compute_plane.prepare_worker_thinking({**body, "think": invalid})
        assert err.value.status_code == 400
    for invalid in (-1, 512, "128", True):
        with pytest.raises(HTTPException) as err:
            compute_plane.prepare_worker_thinking({
                **body, "think": True, "reasoning_budget_tokens": invalid,
            })
        assert err.value.status_code == 400
    with pytest.raises(HTTPException):
        compute_plane.prepare_worker_thinking({
            **body, "think": True, "reasoning_effort": "none",
        })
    with pytest.raises(HTTPException):
        compute_plane.prepare_worker_thinking({
            **body, "think": False, "chat_template_kwargs": "not-an-object",
        })
    with pytest.raises(HTTPException):
        compute_plane.prepare_worker_thinking({
            **body, "thinking_budget_tokens": 32, "reasoning_budget_tokens": 64,
        })


def test_admin_model_policy_pushes_wss_and_routes_verified_cached_models(tmp_path, monkeypatch):
    """Select models at proxy only; a verified model routes even if not loaded."""
    import time
    import compute_plane

    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        write = {"X-SimpleAI-Admin-Action": "1"}
        policy_url = "/admin/api/compute/model-policy"
        assert client.get(policy_url, auth=ADMIN).json()["models"] == []
        assert client.post(policy_url, auth=ADMIN, headers=write,
                           json={"models": ["unknown-id"]}).status_code == 400
        assert client.post(policy_url, auth=ADMIN, headers=write,
                           json={"models": ["qwen35-0.8b-q4"] * 2}).status_code == 400
        assert client.post(policy_url, auth=ADMIN,
                           json={"models": ["qwen35-0.8b-q4"]}).status_code == 403

        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            saved = client.post(
                policy_url, auth=ADMIN, headers=write,
                json={"models": ["qwen35-0.8b-q4", "qwen35-2b-q4"]},
            )
            assert saved.status_code == 200, saved.text
            message = ws.receive_json()
            assert message["type"] == "policy"
            assert message["models"] == ["qwen35-0.8b-q4", "qwen35-2b-q4"]
            ws.send_json({"type": "telemetry",
                          "hardware": {"cpus": 2, "memory_limit_bytes": 2*1024**3},
                          "models": {
                              "installed": ["qwen35-0.8b-q4"],
                              "active": "qwen35-0.8b-q4", "ready": True,
                              "disk_used_bytes": 500000000,
                              "disk_limit_bytes": 2*1024**3,
                              "capabilities": {
                                  "qwen35-0.8b-q4": {"status": "supported",
                                      "reason": "Actual inference passed"},
                                  "qwen35-2b-q4": {"status": "supported",
                                      "reason": "Passed, unloaded"},
                              },
                          }})
            for _ in range(100):
                if compute_plane.endpoints("local/qwen35-2b-q4"):
                    break
                time.sleep(0.02)
            endpoints = compute_plane.endpoints("local/qwen35-2b-q4")
            assert len(endpoints) == 1
            assert endpoints[0]["model"] == "qwen35-2b-q4"
            nodes = client.get("/admin/api/compute/nodes", auth=ADMIN).json()["nodes"]
            assert nodes[0]["models"]["capabilities"]["qwen35-2b-q4"]["status"] == "supported"
            assert nodes[0]["models"]["disk_limit_bytes"] == 2*1024**3

            # A supported but currently unloaded model is exposed to routing,
            # but it never receives a private prompt on an untrusted friend PC.
            private = client.post(
                "/v1/chat/completions",
                json={"model": "local/qwen35-2b-q4",
                      "messages": [{"role": "user", "content": "private secret"}]},
                headers={"Authorization": "Bearer local-test-key"},
            )
            assert private.status_code in (403, 502)
            assert "not trusted" in private.text.lower()

            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(
                    client.post, "/v1/chat/completions",
                    json={"model": "local/qwen35-2b-q4",
                          "aiproxy_visibility": "public",
                          "messages": [{"role": "user", "content": "public request"}]},
                    headers={"Authorization": "Bearer local-test-key"},
                )
                run = ws.receive_json()
                assert run["type"] == "run"
                assert run["model"] == "qwen35-2b-q4"
                assert run["payload"]["messages"][0]["content"] == "public request"
                reply = {"id": "chatcmpl-test", "object": "chat.completion",
                         "choices": [{"index": 0, "message":
                          {"role": "assistant", "content": "Ready"}, "finish_reason": "stop"}]}
                ws.send_json({"type": "chunk", "id": run["id"],
                              "body": base64.b64encode(json.dumps(reply).encode()).decode()})
                ws.send_json({"type": "end", "id": run["id"], "status": 200})
                answer = future.result(timeout=10)
            assert answer.status_code == 200, answer.text
            assert answer.json()["choices"][0]["message"]["content"] == "Ready"

            # Clearing the desired list disables *all* managed model routes.
            cleared = client.post(policy_url, auth=ADMIN, headers=write,
                                  json={"models": []})
            assert cleared.status_code == 200
            update_message = ws.receive_json()
            if update_message.get("type") == "cancel":
                update_message = ws.receive_json()
            assert update_message["type"] == "policy"
            assert update_message["models"] == []
            assert compute_plane.endpoints("local/qwen35-2b-q4") == []
            assert compute_plane.endpoints("local/qwen35-0.8b-q4") == []


def test_automatic_policy_moves_models_to_node_fit_and_resolves_exact_model(tmp_path, monkeypatch):
    """Full admin -> WSS telemetry -> per-node policy -> auto routing path."""
    import compute_plane
    from compute_catalog import CATALOG
    selected = ["qwen35-9b-q4", "qwen35-4b-q4", "qwen35-2b-q4", "qwen35-0.8b-q4"]
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        headers = {"X-SimpleAI-Admin-Action": "1"}
        response = client.post("/admin/api/compute/model-policy",
                               auth=ADMIN, headers=headers, json={"models": selected})
        assert response.status_code == 200, response.text
        mode = client.post("/admin/api/compute/placement",
                           auth=ADMIN, headers=headers, json={"mode": "auto"})
        assert mode.status_code == 200 and mode.json()["mode"] == "auto"
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            # Before first telemetry, the safe baseline is the global list.
            first_policy = ws.receive_json()
            assert first_policy["models"] == selected
            ws.send_json({
                "type": "telemetry",
                "hardware": {"memory_limit_bytes": 8 * 1024**3, "cpus": 4},
                "models": {
                    "disk_limit_bytes": 8 * 1024**3, "installed": selected,
                    "capabilities": {mid: {"status": "supported"} for mid in selected},
                    "active": "qwen35-4b-q4", "ready": True,
                },
            })
            optimized = ws.receive_json()
            assert optimized["models"] == ["qwen35-4b-q4", "qwen35-2b-q4", "qwen35-0.8b-q4"]
            # Global approval and node assignment must agree for this
            # hardware, so small models appear in Playground and /v1/models.
            assert compute_plane.endpoints("local/qwen35-0.8b-q4")
            visible = client.get("/v1/models", headers={
                "Authorization": "Bearer local-test-key"})
            assert visible.status_code == 200, visible.text
            model_ids = {model["id"] for model in visible.json()["data"]}
            assert {"local/qwen35-0.8b-q4",
                    "local/qwen35-2b-q4",
                    "local/qwen35-4b-q4",
                    "local/auto"}.issubset(model_ids)
            # The enrolled friend node is untrusted: private auto requests
            # must not choose it even when its models passed self-tests.
            assert compute_plane.automatic_endpoints({"aiproxy_compute_tier": "quality"}) == []
            quality = compute_plane.automatic_endpoints({
                "aiproxy_compute_tier": "quality", "aiproxy_visibility": "public"})
            assert len(quality) == 1 and quality[0]["model"] == "qwen35-4b-q4"
            fast = compute_plane.automatic_endpoints({
                "aiproxy_compute_tier": "fast", "aiproxy_visibility": "public"})
            assert len(fast) == 1 and fast[0]["model"] == "qwen35-2b-q4"
            assert client.get("/admin/api/compute/placement", auth=ADMIN).json()["mode"] == "auto"



def test_recommendations_distinguish_hard_ram_limit_from_temporary_usage():
    """A warmed 2B model can use free RAM without making 4B permanently too large."""
    import compute_plane

    def node(limit_gib):
        return {
            "hardware_json": json.dumps({
                "memory_limit_bytes": limit_gib * 1024**3,
                "memory_available_bytes": 1024**3,
                "disk_free_bytes": 100 * 1024**3,
            }),
            "models_json": json.dumps({
                "active": "qwen35-2b-q4",
                "installed": ["qwen35-2b-q4"],
                "disk_limit_bytes": 8 * 1024**3,
            }),
        }

    small = compute_plane.model_recommendations(node(3))
    assert small["qwen35-4b-q4"]["grade"] == "too_large"
    bigger = compute_plane.model_recommendations(node(6))
    assert bigger["qwen35-4b-q4"]["grade"] in ("possible", "recommended")
    assert bigger["qwen35-4b-q4"]["grade"] != "too_large"
    assert bigger["qwen35-9b-q4"]["grade"] == "too_large"


def test_models_endpoint_advertises_connected_approved_verified_worker(tmp_path, monkeypatch):
    """Public model registry and live Playground must share compute eligibility."""
    import time
    import compute_plane
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        headers = {"X-SimpleAI-Admin-Action": "1"}
        updated = client.post("/admin/api/compute/model-policy", auth=ADMIN,
                              headers=headers, json={"models": ["qwen35-4b-q4"]})
        assert updated.status_code == 200
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            assert ws.receive_json()["type"] == "policy"
            ws.send_json({"type": "telemetry", "hardware": {"arch": "x86_64", "cpus": 2},
                          "models": {"active": "qwen35-4b-q4", "ready": True,
                                     "capabilities": {"qwen35-4b-q4":
                                                      {"status": "supported"}}}})
            for _ in range(40):
                if compute_plane.endpoints("local/qwen35-4b-q4"):
                    break
                time.sleep(0.025)
            assert compute_plane.endpoints("local/qwen35-4b-q4")
            response = client.get("/v1/models",
                                  headers={"Authorization": "Bearer local-test-key"})
            assert response.status_code == 200, response.text
            ids = [item["id"] for item in response.json()["data"]]
            assert "local/qwen35-4b-q4" in ids
            assert "local/auto" in ids


def test_compute_events_capture_lifecycle_without_heartbeat_or_secrets(tmp_path, monkeypatch):
    """Admin lifecycle events are bounded metadata, distinct from prompt logs."""
    import time
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node = identity["node_id"]
        url = "/admin/api/compute/events"
        assert client.get(url).status_code in (401, 403)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            report = {"type": "telemetry", "hardware": {"version": "0.1.0"},
                      "models": {"active": "qwen35-0.8b-q4", "ready": True,
                                 "capabilities": {"qwen35-0.8b-q4":
                                                   {"status": "supported"}}}}
            ws.send_json(report)
            for _ in range(30):
                events = client.get(url + "?node_id=" + node, auth=ADMIN).json()["events"]
                if any(event["event"] == "model_loaded" for event in events):
                    break
                time.sleep(.025)
            events = client.get(url + "?node_id=" + node, auth=ADMIN).json()["events"]
            types = [event["event"] for event in events]
            assert "enrolled" in types and "connected" in types
            assert "model_test" in types and "model_loaded" in types
            initial_count = len(events)
            ws.send_json(report)  # A heartbeat is not an audit-worthy event.
            time.sleep(.08)
            events = client.get(url + "?node_id=" + node, auth=ADMIN).json()["events"]
            assert len(events) == initial_count
            trust = client.post(
                f"/admin/api/compute/nodes/{node}/trust",
                auth=ADMIN, headers={"X-SimpleAI-Admin-Action": "1"},
                json={"allow_private": True})
            assert trust.status_code == 200
            trust = client.post(
                f"/admin/api/compute/nodes/{node}/trust",
                auth=ADMIN, headers={"X-SimpleAI-Admin-Action": "1"},
                json={"allow_private": False})
            assert trust.status_code == 200
        events = client.get(url + "?node_id=" + node, auth=ADMIN).json()["events"]
        types = [event["event"] for event in events]
        assert "disconnected" in types
        assert "private_access_enabled" in types
        assert "private_access_disabled" in types
        assert all(set(event) == {"id", "node_id", "event", "model", "status",
                                  "detail", "created_at", "occurred_at",
                                  "delivery_delay_seconds"} for event in events)
        assert all(event["occurred_at"] is not None for event in events)
        dump = json.dumps(events)
        assert identity["node_secret"] not in dump
        assert "secret prompt" not in dump
        assert client.get(url + "?limit=999", auth=ADMIN).status_code == 422
        assert len(client.get(url + "?limit=2", auth=ADMIN).json()["events"]) == 2


def test_compute_events_reject_unapproved_categories(tmp_path, monkeypatch):
    import compute_plane
    with fixture_client(tmp_path, monkeypatch):
        try:
            compute_plane._event("node", "arbitrary worker input")
        except ValueError:
            pass
        else:
            raise AssertionError("Unapproved event names must be rejected")


def test_proxy_signals_only_update_capable_authenticated_worker(tmp_path, monkeypatch):
    import compute_plane
    monkeypatch.setattr(compute_plane, "_latest_worker_release", "a" * 40)
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, "update_protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            notice = ws.receive_json()
            assert notice == {"type": "update_available", "revision": "a" * 40}
            events = client.get("/admin/api/compute/events",
                                auth=ADMIN, params={"node_id": identity["node_id"]}).json()["events"]
            assert any(e["event"] == "update_offered" for e in events)
        with client.websocket_connect("/compute/ws") as legacy:
            legacy.send_json({"type": "auth", "protocol": 1, **identity})
            assert legacy.receive_json()["type"] == "auth_ok"
            # Legacy workers receive only the normal policy path.
            legacy.send_json({"type": "telemetry", "hardware": {}, "models": {}})
            # No unrecognized release message is sent to an old worker.
            events = client.get("/admin/api/compute/events",
                                auth=ADMIN, params={"node_id": identity["node_id"]}).json()["events"]
            assert sum(e["event"] == "update_offered" for e in events) == 1


def test_proxy_release_poll_requires_successful_published_commit(monkeypatch):
    import asyncio
    import compute_plane
    monkeypatch.setattr(compute_plane, "_latest_worker_release", "")
    monkeypatch.setattr(compute_plane, "_release_last_checked", 0)

    class FakeConn:
        update_capable = True
        last_update_notice = ""
        node_id = "f" * 32
        def __init__(self):
            self.messages = []
        async def send(self, message):
            self.messages.append(message)

    conn = FakeConn()
    monkeypatch.setattr(compute_plane, "_connections", {conn.node_id: conn})
    events = []
    monkeypatch.setattr(compute_plane, "_event",
                        lambda node_id, kind, **kwargs: events.append((node_id, kind)))
    async def valid_release():
        return "b" * 40
    async def unavailable():
        return None
    monkeypatch.setattr(compute_plane, "_fetch_worker_release", valid_release)
    assert asyncio.run(compute_plane._check_worker_release_once()) == "b" * 40
    assert conn.messages == [{"type": "update_available", "revision": "b" * 40}]
    assert asyncio.run(compute_plane._check_worker_release_once()) == "b" * 40
    assert len(conn.messages) == 1
    assert events == [(conn.node_id, "update_offered")]
    monkeypatch.setattr(compute_plane, "_fetch_worker_release", unavailable)
    assert asyncio.run(compute_plane._check_worker_release_once()) is None
    assert compute_plane._latest_worker_release == "b" * 40


def test_host_updater_status_is_restricted_in_admin_nodes_and_mcp(tmp_path, monkeypatch):
    import time
    import compute_plane
    from simpleai_mcp_tools import _public_worker
    now = int(time.time())
    valid = {
        "schema": 1, "reported_at": now,
        "last_check_at": now-30, "last_success_at": now-60,
        "last_failure_at": 0, "last_result": "updated",
        "last_error": "none", "last_source": "proxy",
        "listener_active": True, "timer_enabled": True,
        "untrusted_secrets": "DO_NOT_SHOW",
    }
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with compute_plane._db() as db:
            db.execute("UPDATE ComputeNodes SET models_json=? WHERE id=?",
                       (json.dumps({"host_updater": valid}), identity["node_id"]))
            node = dict(db.execute("SELECT * FROM ComputeNodes WHERE id=?",
                                   (identity["node_id"],)).fetchone())
        safe = compute_plane._public_node(node)
        assert safe["models"]["host_updater"]["last_success_at"] == now-60
        assert "untrusted_secrets" not in json.dumps(safe)
        assert _public_worker(node)["models"]["host_updater"]["listener_active"] is True
        listed = client.get("/admin/api/compute/nodes", auth=ADMIN).json()["nodes"]
        assert listed[0]["models"]["host_updater"]["last_result"] == "updated"
        for invalid in ({"last_result": ["evil"]}, {"last_error": {}},
                        {"timer_enabled": 1}, {"reported_at": -1}):
            assert compute_plane._safe_host_updater({**valid, **invalid}) is None
        assert compute_plane._safe_host_updater(None) is None


def test_current_build_revision_skips_redundant_update_notice(tmp_path, monkeypatch):
    import compute_plane
    sha = "a" * 40
    monkeypatch.setattr(compute_plane, "_latest_worker_release", sha)
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with client.websocket_connect("/compute/ws") as current:
            current.send_json({"type": "auth", "protocol": 1, "update_protocol": 1,
                               "build_revision": sha, **identity})
            assert current.receive_json()["type"] == "auth_ok"
            events = client.get("/admin/api/compute/events",
                                auth=ADMIN, params={"node_id":identity["node_id"]}).json()["events"]
            assert not any(e["event"] == "update_offered" for e in events)
        with client.websocket_connect("/compute/ws") as older:
            older.send_json({"type": "auth", "protocol": 1, "update_protocol": 1,
                             "build_revision": "b" * 40, **identity})
            assert older.receive_json()["type"] == "auth_ok"
            assert older.receive_json() == {"type": "update_available", "revision": sha}


def test_wss_network_status_strips_untrusted_worker_fields(tmp_path, monkeypatch):
    import compute_plane
    from simpleai_mcp_tools import _public_worker
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        current = int(__import__("time").time())
        network = {
            "connected_since": current-20,
            "ping_rtt_ms": 17,
            "reconnect_count": 4,
            "last_disconnect_at": current-25,
            "last_disconnect_code": "transport_error",
            "leak": "sk-secret-private",
        }
        with compute_plane._db() as db:
            db.execute("UPDATE ComputeNodes SET models_json=? WHERE id=?",
                       (json.dumps({"network": network}), identity["node_id"]))
            row = dict(db.execute("SELECT * FROM ComputeNodes WHERE id=?",
                                  (identity["node_id"],)).fetchone())
        safe = compute_plane._public_node(row)["models"]["network"]
        assert safe["ping_rtt_ms"] == 17
        assert safe["last_disconnect_code"] == "transport_error"
        assert safe["connected_since"] == current-20
        assert "leak" not in safe
        assert "sk-secret-private" not in json.dumps(_public_worker(row))
        assert _public_worker(row)["models"]["network"]["reconnect_count"] == 4
        for broken in [
            {"ping_rtt_ms": "slow"},
            {"ping_rtt_ms": 10**20},
            {"last_disconnect_code": ["SECRET"]},
            {"reconnect_count": -1},
            {"connected_since": current + 100000},
        ]:
            result = compute_plane._safe_worker_network({**network, **broken})
            assert result is not None
            assert "SECRET" not in json.dumps(result)
            assert result["ping_rtt_ms"] is None or result["ping_rtt_ms"] <= 300000


def test_reconnect_never_blocks_on_stale_websocket_shutdown(monkeypatch):
    """An unresponsive obsolete TCP session must not block another login."""
    import asyncio
    import compute_plane as plane
    old_connections = plane._connections
    notifications = []
    monkeypatch.setattr(plane, "_connections", {})
    monkeypatch.setattr(plane, "_event",
                        lambda node_id, event, **kw: notifications.append(
                            (node_id, event, kw.get("detail", ""))))
    class StalledSocket:
        async def close(self, *, code):
            await asyncio.Event().wait()
    async def scenario():
        node = "a" * 32
        old = plane.NodeConnection(ws=StalledSocket(), node_id=node)
        new = plane.NodeConnection(ws=StalledSocket(), node_id=node)
        plane._connections[node] = old
        # If the registry awaited old.ws.close (the previous implementation)
        # this would hang and time out.
        await asyncio.wait_for(plane._activate_connection(new), timeout=0.25)
        assert plane._connections[node] is new
        assert notifications and notifications[0][1] == "connection_replaced"
        assert "telemetry_gap_s=" in notifications[0][2]
        tasks = list(plane._retiring_connections)
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        plane._retiring_connections.difference_update(tasks)
    asyncio.run(scenario())


def test_websocket_disconnect_retains_safe_reason_and_telemetry_gap(tmp_path, monkeypatch):
    # Synchronous TestClient close can result in either a clean or disconnect
    # close code, but neither should leak the exception reason.
    import compute_plane
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json({"type": "telemetry", "hardware": {}, "models": {}})
        items = client.get("/admin/api/compute/events",
                           auth=ADMIN, params={"node_id":identity["node_id"]}).json()["events"]
        disconnects = [x for x in items if x["event"] == "disconnected"]
        assert disconnects
        assert "uptime_s=" in disconnects[0]["detail"]
        assert "telemetry_gap_s=" in disconnects[0]["detail"]
        assert "code=" in disconnects[0]["detail"]



def test_live_runtime_is_ephemeral_and_admin_only(tmp_path, monkeypatch):
    import time
    import compute_plane as plane

    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node = identity["node_id"]
        assert client.get("/admin/api/compute/live").status_code in (401, 403)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            initial = client.get("/admin/api/compute/live", auth=ADMIN).json()
            assert initial["nodes"][node] is None
            ws.send_json({"type": "runtime", "sample": {
                "phase": "generating", "model": "qwen35-0.8b-q4",
                "kind": "inference", "generation_tps": 12.5, "decoded_tokens": 42,
                "cpu": 45, "container_cpu": 101, "ram_used": 1024, "ram_limit": 2048,
                "prompt": "secret text", "llama_rss": True}})
            for _ in range(100):
                data = client.get("/admin/api/compute/live", auth=ADMIN).json()["nodes"].get(node)
                if data is not None:
                    break
                time.sleep(.02)
            assert data is not None
            assert data["sample"]["generation_tps"] == 12.5
            assert data["sample"]["decoded_tokens"] == 42
            assert data["sample"]["container_cpu"] is None
            assert data["sample"]["llama_rss"] is None
            assert "prompt" not in data["sample"]
            with plane._db() as db:
                row = db.execute("SELECT models_json FROM ComputeNodes WHERE id=?", (node,)).fetchone()
                assert "generation_tps" not in row["models_json"]
            # Simulate an expired sample without a slow real-time sleep.
            plane._connections[node].runtime_received_at -= 10
            assert client.get("/admin/api/compute/live", auth=ADMIN).json()["nodes"][node] is None
        assert node not in client.get("/admin/api/compute/live", auth=ADMIN).json()["nodes"]



def test_inference_audit_real_disconnect_never_falls_back(tmp_path, monkeypatch):
    import time
    import compute_plane as plane
    import main_impl as core
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node = identity["node_id"]
        assert client.get("/admin/api/compute/inference-stats").status_code in (401, 403)
        candidate = {"name": "compute-first", "node_id": node, "model": "qwen35-0.8b-q4",
                     "api_mode": "compute_worker", "allow_private": False}
        monkeypatch.setattr(core, "resolve_requested_model", lambda model: [candidate, dict(candidate, name="fallback")])
        with ThreadPoolExecutor(max_workers=1) as executor:
            with client.websocket_connect("/compute/ws") as ws:
                ws.send_json({"type": "auth", "protocol": 1, **identity})
                assert ws.receive_json()["type"] == "auth_ok"
                call = executor.submit(client.post, "/v1/chat/completions",
                    json={"model": "local/qwen35-0.8b-q4", "stream": False,
                          "aiproxy_visibility": "public", "messages": [{"role":"user","content":"not audit data"}]},
                    headers={"Authorization": "Bearer local-test-key"})
                run = ws.receive_json()
                assert run["type"] == "run"
                ws.send_json({"type":"chunk", "id":run["id"],
                              "body":base64.b64encode(b'{"choices":').decode()})
            result = call.result(timeout=15)
            assert result.status_code == 502, result.text
        assert node not in plane._reservations
        stats = client.get("/admin/api/compute/inference-stats", auth=ADMIN).json()
        assert stats["counts"]["uncertain"] == 1
        assert stats["counts"]["failed"] == 0
        assert stats["total"] == 1
        with sqlite3.connect(str(core.DB_PATH)) as db:
            attempt = db.execute("SELECT id,request_id,outcome,reason FROM ComputeInferenceAttempts").fetchone()
            assert attempt[0] == run["id"] and attempt[2:] == ("uncertain","transport_lost")
            assert db.execute("SELECT request_id,action FROM ProviderAttempts").fetchall() == [(attempt[1],"compute_no_retry")]


def test_inference_audit_outcomes_cleanup_and_stream_latency(tmp_path, monkeypatch):
    import asyncio
    import pytest
    import compute_plane as plane
    with fixture_client(tmp_path, monkeypatch) as client:
        node = enroll_node(client)["node_id"]
        candidate = {"node_id":node, "model":"qwen35-0.8b-q4"}
        class Socket:
            def __init__(self):
                self.mode = "success"
                self.sent = []
            async def send_json(self, msg):
                self.sent.append(msg)
                if msg["type"] != "run":
                    return
                q = conn.pending[msg["id"]]
                if self.mode == "success":
                    for part in (b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
                                 b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n',
                                 b'data: [DONE]\n\n'):
                        q.put_nowait({"type":"chunk","body":base64.b64encode(part).decode()})
                    q.put_nowait({"type":"end","status":200})
                elif self.mode == "worker_error":
                    q.put_nowait({"type":"error","error":"PRIVATE_DIAGNOSTIC_TEXT"})
                elif self.mode == "missing_done":
                    q.put_nowait({"type":"end","status":200})
                elif self.mode == "invalid_response":
                    q.put_nowait({"type":"end","status":200})
        sock = Socket()
        conn = plane.NodeConnection(ws=sock,node_id=node)
        monkeypatch.setitem(plane._connections,node,conn)
        async def run():
            # A regression must fail quickly, not wait an hour for production timeout.
            monkeypatch.setattr(plane, "_INFERENCE_TIMEOUT", 1)
            async def prepare(stream=True):
                return await plane.forward(candidate,{"stream":stream,"aiproxy_visibility":"public"})
            response = await prepare()
            assert b"[DONE]" in b"".join([x async for x in response.body_iterator])
            sock.mode = "worker_error"
            with pytest.raises(plane.ComputeInferenceError, match="worker error"):
                await prepare()
            sock.mode = "missing_done"
            with pytest.raises(plane.ComputeInferenceError, match="missing stream done"):
                await prepare()
            sock.mode = "invalid_response"
            with pytest.raises(plane.ComputeInferenceError, match="invalid response"):
                await prepare(False)
            sock.mode = "hang"
            task = asyncio.create_task(prepare())
            for _ in range(100):
                if conn.pending:
                    break
                await asyncio.sleep(.001)
            assert conn.pending
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(2):
                    await task
            monkeypatch.setattr(plane,"_INFERENCE_TIMEOUT",.01)
            with pytest.raises(plane.ComputeInferenceError, match="timeout"):
                await prepare()
            assert not conn.pending and node not in plane._reservations
        asyncio.run(run())
        stats = client.get("/admin/api/compute/inference-stats", auth=ADMIN).json()
        assert stats["counts"] == {"succeeded":1,"failed":3,"cancelled":1,"uncertain":1,"running":0}
        assert stats["metrics"]["first_output_samples"] == 1
        assert stats["metrics"]["avg_first_output_ms"] >= stats["metrics"]["avg_first_byte_ms"]
        with plane._db() as db:
            assert all("PRIVATE_DIAGNOSTIC_TEXT" not in str(tuple(row)) for row in db.execute("SELECT * FROM ComputeInferenceAttempts"))
        assert len([m for m in sock.sent if m["type"]=="run"]) == 6


def test_full_pending_queue_on_disconnect_is_not_lost(monkeypatch):
    import asyncio
    import compute_plane as plane
    async def run():
        conn = plane.NodeConnection(ws=None,node_id="a"*32)
        q = asyncio.Queue(maxsize=1)
        conn.pending["request"] = q
        chunk = {"type":"chunk","body":"eA=="}
        q.put_nowait(chunk)
        plane._disconnect_pending(conn)
        assert await plane._pending_item(conn,q,.01) == chunk
        assert await plane._pending_item(conn,q,.01) is plane._TRANSPORT_LOST
        plane._forget_pending(conn,"request",q)
        assert not conn.pending
    asyncio.run(run())


def test_audit_storage_failure_does_not_change_inference_cleanup(tmp_path, monkeypatch):
    import asyncio
    import compute_plane as plane
    with fixture_client(tmp_path, monkeypatch) as client:
        node = enroll_node(client)["node_id"]
        class Socket:
            async def send_json(self,msg):
                if msg["type"] == "run":
                    q = conn.pending[msg["id"]]
                    q.put_nowait({"type":"chunk","body":base64.b64encode(b'{"choices":[]}').decode()})
                    q.put_nowait({"type":"end","status":200})
        conn = plane.NodeConnection(ws=Socket(),node_id=node)
        monkeypatch.setitem(plane._connections,node,conn)
        original_connect = plane.sqlite3.connect
        def connect(path, *args, **kwargs):
            if kwargs.get("timeout") == 0.1:
                raise sqlite3.OperationalError("simulated busy audit DB")
            return original_connect(path,*args,**kwargs)
        monkeypatch.setattr(plane.sqlite3,"connect",connect)
        monkeypatch.setattr(plane,"_audit_write_failures",0)
        result = asyncio.run(plane.forward({"node_id":node,"model":"qwen35-0.8b-q4"},
                                          {"aiproxy_visibility":"public","stream":False}))
        assert result.status_code == 200
        assert not conn.pending and node not in plane._reservations
        assert plane._audit_write_failures == 2



def test_pending_item_preserves_external_cancellation(monkeypatch):
    import asyncio
    import pytest
    import compute_plane as plane

    async def run():
        conn = plane.NodeConnection(ws=None, node_id="a"*32)
        q = asyncio.Queue()
        task = asyncio.create_task(plane._pending_item(conn, q, 1))
        await asyncio.sleep(0)
        # Queue becomes readable in the same event-loop turn as cancellation.
        q.put_nowait({"type": "end", "status": 200})
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(2):
                await task
    asyncio.run(run())



def test_global_compute_queue_chooses_first_free_compatible_worker(monkeypatch):
    import asyncio
    from collections import Counter, OrderedDict
    import compute_plane as plane
    import pytest

    for key,value in (("_reservations",{}),("_prefetch_reservations",{}),
                      ("_started_reservations",{}),("_queue_waiters",OrderedDict()),
                      ("_queue_counts",Counter())):
        monkeypatch.setattr(plane,key,value)
    a,b="a"*32,"b"*32
    ca=plane.NodeConnection(ws=None,node_id=a,prefetch_capable=True)
    cb=plane.NodeConnection(ws=None,node_id=b)
    monkeypatch.setattr(plane,"_connections",{a:ca,b:cb})
    pool=[{"node_id":a,"model":"m"},{"node_id":b,"model":"m"}]

    async def exercise():
        ea,ta,_,pa,_=await plane._reserve_pool(pool,timeout=1)
        assert ea["node_id"]==a and not pa
        plane._started_reservations[ta]=(ca,"m")
        eb,tb,_,pb,_=await plane._reserve_pool(pool,timeout=1)
        assert eb["node_id"]==b and not pb  # idle beats prefetch
        ep,tp,_,pp,_=await plane._reserve_pool(pool,timeout=1)
        assert ep["node_id"]==a and pp
        assert plane.queue_status()["prefetch_reserved"]==1
        waiting=asyncio.create_task(plane._reserve_pool(pool,timeout=1))
        await asyncio.sleep(.01)
        assert not waiting.done() and plane.queue_status()["waiting"]==1
        plane._release(b,tb)
        ef,tf,_,pf,_=await asyncio.wait_for(waiting,1)
        assert ef["node_id"]==b and not pf
        plane._release(a,ta)
        assert plane._reservations[a]==tp
        assert not plane._prefetch_reservations
        # The promoted lease must acknowledge its start before another prefetch.
        waiting=asyncio.create_task(plane._reserve_pool(pool,timeout=1))
        await asyncio.sleep(.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert plane.queue_status()["waiting"]==0
        with pytest.raises(plane.ComputeQueueError,match="wait timeout"):
            await plane._reserve_pool(pool,timeout=.01)
        plane._release(a,tp)
        plane._release(b,tf)
        assert not plane._reservations and not plane._started_reservations
        assert plane.queue_status()["counts"]["timed_out"]==1

    asyncio.run(exercise())


def test_global_queue_capacity_and_cancelled_client(monkeypatch):
    import asyncio
    from collections import Counter, OrderedDict
    import compute_plane as plane
    import pytest
    node="a"*32
    conn=plane.NodeConnection(ws=None,node_id=node)
    monkeypatch.setattr(plane,"_connections",{node:conn})
    monkeypatch.setattr(plane,"_reservations",{node:"busy"})
    monkeypatch.setattr(plane,"_prefetch_reservations",{})
    monkeypatch.setattr(plane,"_started_reservations",{})
    monkeypatch.setattr(plane,"_queue_waiters",OrderedDict())
    monkeypatch.setattr(plane,"_queue_counts",Counter())
    monkeypatch.setattr(plane,"_MAX_QUEUE",1)
    pool=[{"node_id":node,"model":"m"}]

    async def exercise():
        wait=asyncio.create_task(plane._reserve_pool(pool,timeout=1))
        await asyncio.sleep(.01)
        with pytest.raises(plane.ComputeQueueError) as err:
            await plane._reserve_pool(pool,timeout=1)
        assert err.value.status_code==429
        wait.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wait
        async def disconnected():
            return True
        with pytest.raises(asyncio.CancelledError):
            await plane._reserve_pool(pool,timeout=1,disconnected=disconnected)
        assert plane.queue_status()["waiting"]==0
        assert plane._reservations=={node:"busy"}

    asyncio.run(exercise())


def test_three_http_requests_share_two_legacy_workers(tmp_path,monkeypatch):
    import time
    import compute_plane as plane
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS","5")
    with fixture_client(tmp_path,monkeypatch) as client:
        a,b=enroll_node(client),enroll_node(client)
        model="qwen35-0.8b-q4"
        body={"model":"local/"+model,"aiproxy_visibility":"public",
              "messages":[{"role":"user","content":"test"}]}
        headers={"Authorization":"Bearer local-test-key"}
        with client.websocket_connect("/compute/ws") as wa, client.websocket_connect("/compute/ws") as wb:
            for ws,identity in ((wa,a),(wb,b)):
                ws.send_json({"type":"auth","protocol":1,**identity})
                assert ws.receive_json()["type"]=="auth_ok"
                ws.send_json({"type":"telemetry","hardware":{},
                              "models":{"active":model,"ready":True}})
            for _ in range(100):
                if len(plane.endpoints("local/"+model))==2:
                    break
                time.sleep(.02)
            assert len(plane.endpoints("local/"+model))==2
            def reply(ws,run):
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(b'{"choices":[{"message":{"content":"OK"}}]}').decode()})
                ws.send_json({"type":"end","id":run["id"],"status":200})
            with ThreadPoolExecutor(max_workers=3) as executor:
                futures=[executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers) for _ in range(3)]
                ra,rb=wa.receive_json(),wb.receive_json()
                assert ra["type"]==rb["type"]=="run"
                for _ in range(100):
                    if plane.queue_status()["waiting"]==1:
                        break
                    time.sleep(.02)
                assert plane.queue_status()["waiting"]==1
                reply(wb,rb)
                rc=wb.receive_json()
                assert rc["type"]=="run" and rc["id"] not in (ra["id"],rb["id"])
                reply(wb,rc)
                reply(wa,ra)
                assert [f.result(timeout=10).status_code for f in futures]==[200,200,200]
            assert not plane._reservations and not plane._prefetch_reservations
            assert client.get("/admin/api/compute/queue").status_code==401
            q=client.get("/admin/api/compute/queue",auth=ADMIN).json()
            assert q["waiting"]==0 and q["reserved"]==0


def test_negotiated_prefetch_dispatches_before_first_completion(tmp_path,monkeypatch):
    import time
    import compute_plane as plane
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS","5")
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        model="qwen35-0.8b-q4"
        body={"model":"local/"+model,"aiproxy_visibility":"public",
              "messages":[{"role":"user","content":"test"}]}
        headers={"Authorization":"Bearer local-test-key"}
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,"prefetch_protocol":1,**identity})
            assert ws.receive_json()["prefetch_protocol"]==1
            ws.send_json({"type":"telemetry","hardware":{},
                          "models":{"active":model,"ready":True}})
            for _ in range(100):
                if plane.endpoints("local/"+model):
                    break
                time.sleep(.02)
            assert plane.endpoints("local/"+model)
            def ack(run,kind):
                ws.send_json({"type":kind,"id":run["id"]})
            def reply(run,stream):
                data=b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n' if stream else b'{"choices":[{"message":{"content":"OK"}}]}'
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(data).decode()})
                ws.send_json({"type":"end","id":run["id"],"status":200})
            with ThreadPoolExecutor(max_workers=3) as executor:
                f1=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                r1=ws.receive_json()
                ack(r1,"accepted")
                ack(r1,"started")
                f2=executor.submit(client.post,"/v1/chat/completions",json={**body,"stream":True},headers=headers)
                r2=ws.receive_json()
                assert r2["type"]=="run" and r2["queue_wait_ms"]>0
                ack(r2,"accepted")
                f3=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                for _ in range(100):
                    if plane.queue_status()["waiting"]==1:
                        break
                    time.sleep(.02)
                assert plane.queue_status()["waiting"]==1
                assert plane.queue_status()["prefetch_reserved"]==1
                reply(r1,False)
                ack(r2,"started")  # no second dispatch required
                r3=ws.receive_json()
                assert r3["type"]=="run" and r3["queue_wait_ms"]>0
                ack(r3,"accepted")
                reply(r2,True)
                ack(r3,"started")
                reply(r3,False)
                assert f1.result(timeout=10).status_code==200
                result=f2.result(timeout=10)
                assert result.status_code==200 and "[DONE]" in result.text
                assert f3.result(timeout=10).status_code==200
                assert len({r1["id"],r2["id"],r3["id"]})==3
            assert not plane._reservations and not plane._prefetch_reservations



def test_cross_model_prefetch_requires_fresh_session_residency(monkeypatch):
    import pytest
    import asyncio
    import time
    from collections import Counter, OrderedDict
    import compute_plane as plane
    node="node"
    conn=plane.NodeConnection(ws=None,node_id=node,prefetch_capable=True)
    for k,v in (("_connections",{node:conn}),("_reservations",{node:"active"}),
                ("_prefetch_reservations",{}),("_started_reservations",{"active":(conn,"a")}),
                ("_queue_waiters",OrderedDict()),("_queue_counts",Counter())):
        monkeypatch.setattr(plane,k,v)
    async def run():
        pool=[{"node_id":node,"model":"b"}]
        for protocol,ready,age in [(False,True,0),(True,False,0),(True,True,31)]:
            conn.runtime_capable=protocol
            conn.resident_models=frozenset({"b"}) if ready else frozenset()
            conn.last_telemetry_at=time.monotonic()-age
            with pytest.raises(plane.ComputeQueueError) as err:
                await plane._reserve_pool(pool,timeout=.01)
            assert err.value.reason=="wait_timeout" and not plane._prefetch_reservations
        conn.last_telemetry_at=time.monotonic()
        _,token,_,prefetch,_=await plane._reserve_pool(pool,timeout=1)
        assert prefetch and plane._prefetch_reservations[node]==token
        plane._release(node,token)
        assert plane._reservations[node]=="active"
    asyncio.run(run())


def test_resident_telemetry_rejects_untrusted_fields():
    import compute_plane as plane
    a="qwen35-0.8b-q4"
    b="qwen35-2b-q4"
    maximum,rows,counts=plane._safe_residency({
        "runtime_protocol":1,"max_loaded_models":3,
        "loaded_models":[{"model":a,"ready":True,"port":123,"prompt":"private",
                          "rss_bytes":123,"reserved_bytes":456,"load_seconds":3.5},
                         {"model":b,"ready":True,"hits":True,"rss_bytes":-1},
                         {"model":"not-catalog","ready":True}],
        "runtime_counts":{"hits":5,"secret":"no"}})
    assert maximum==3
    assert rows==[{"model":a,"ready":True,"rss_bytes":123,"reserved_bytes":456,"load_seconds":3.5},
                  {"model":b,"ready":True}]
    assert counts=={"hits":5}
    assert plane._safe_residency({"active":a,"ready":True})==(1,[{"model":a,"ready":True}],{})
    maximum,rows,counts=plane._safe_residency({"runtime_protocol":1,"max_loaded_models":1,
        "loaded_models":[{"model":a,"ready":True},{"model":b,"ready":True}]})
    assert rows==[] and maximum==1


def test_two_warm_models_route_and_prefetch_over_real_ws(tmp_path,monkeypatch):
    import time
    import compute_plane as plane
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS","5")
    monkeypatch.setenv("AIPROXY_COMPUTE_MULTI_RUNTIME_ENABLED","1")
    a,b="qwen35-0.8b-q4","qwen35-2b-q4"
    headers={"Authorization":"Bearer local-test-key"}
    def body(mid):
        return {"model":"local/"+mid,"aiproxy_visibility":"public",
                "messages":[{"role":"user","content":"test"}]}
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,"prefetch_protocol":1,
                          "runtime_protocol":1,**identity})
            ack=ws.receive_json()
            assert ack["runtime_protocol"]==1 and ack["prefetch_protocol"]==1
            ws.send_json({"type":"telemetry","hardware":{},
                "models":{"active":a,"ready":True,"runtime_protocol":1,"max_loaded_models":2,
                          "loaded_models":[{"model":a,"ready":True},{"model":b,"ready":True}]}})
            for _ in range(100):
                if plane.endpoints("local/"+a) and plane.endpoints("local/"+b):
                    break
                time.sleep(.02)
            assert plane.endpoints("local/"+a)[0]["compute_metrics"]["warm"]
            assert plane.endpoints("local/"+b)[0]["compute_metrics"]["warm"]
            def accepted(run):
                ws.send_json({"type":"accepted","id":run["id"]})
            def started(run):
                ws.send_json({"type":"started","id":run["id"]})
            def reply(run):
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(b'{"choices":[{"message":{"content":"OK"}}]}').decode()})
                ws.send_json({"type":"end","id":run["id"],"status":200})
            with ThreadPoolExecutor(max_workers=2) as executor:
                first=executor.submit(client.post,"/v1/chat/completions",json=body(a),headers=headers)
                ra=ws.receive_json()
                assert ra["type"]=="run" and ra["model"]==a
                accepted(ra)
                started(ra)
                second=executor.submit(client.post,"/v1/chat/completions",json=body(b),headers=headers)
                rb=ws.receive_json()
                assert rb["type"]=="run" and rb["model"]==b and rb["queue_wait_ms"]>0
                accepted(rb)
                assert plane.queue_status()["prefetch_reserved"]==1
                reply(ra)
                started(rb)
                reply(rb)
                assert first.result(timeout=10).status_code==200
                assert second.result(timeout=10).status_code==200
            assert plane.queue_status()["reserved"]==0 and plane.queue_status()["prefetch_reserved"]==0


def test_concurrent_distinct_models_and_shared_prefetch_over_ws(tmp_path,monkeypatch):
    import time
    import compute_plane as plane
    monkeypatch.setenv("AIPROXY_COMPUTE_CONCURRENT_ENABLED","1")
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS","5")
    monkeypatch.setenv("AIPROXY_COMPUTE_MULTI_RUNTIME_ENABLED","1")
    a,b="qwen35-0.8b-q4","qwen35-2b-q4"
    headers={"Authorization":"Bearer local-test-key"}
    def body(mid):
        return {"model":"local/"+mid,"stream":True,"aiproxy_visibility":"public",
                "messages":[{"role":"user","content":"test"}]}
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,"prefetch_protocol":1,
                          "runtime_protocol":1,"concurrency_protocol":1,**identity})
            ack=ws.receive_json()
            assert ack["concurrency_protocol"]==1
            ws.send_json({"type":"telemetry","hardware":{},
                "models":{"active":a,"ready":True,"runtime_protocol":1,"max_loaded_models":2,
                          "concurrent_max":2,"concurrent_slots":2,"concurrent_ready_models":[a,b],
                          "loaded_models":[{"model":a,"ready":True},{"model":b,"ready":True}]}})
            for _ in range(100):
                conn=plane._connections.get(identity["node_id"])
                if conn and conn.parallel_slots==2 and plane.endpoints("local/"+a) and plane.endpoints("local/"+b):
                    break
                time.sleep(.02)
            assert plane._connections[identity["node_id"]].parallel_slots==2
            def ack_run(run,start=True):
                ws.send_json({"type":"accepted","id":run["id"]})
                if start:
                    ws.send_json({"type":"started","id":run["id"]})
            def chunk(run,word):
                raw=("data: "+json.dumps({"choices":[{"delta":{"content":word}}]})+"\n\n").encode()
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(raw).decode()})
            def finish(run):
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(b"data: [DONE]\n\n").decode()})
                ws.send_json({"type":"end","id":run["id"],"status":200})
            with ThreadPoolExecutor(max_workers=3) as executor:
                first=executor.submit(client.post,"/v1/chat/completions",json=body(a),headers=headers)
                ra=ws.receive_json()
                assert ra["type"]=="run" and ra["model"]==a and ra["concurrent_run"] is True
                ack_run(ra)
                second=executor.submit(client.post,"/v1/chat/completions",json=body(b),headers=headers)
                rb=ws.receive_json()
                assert rb["type"]=="run" and rb["model"]==b and rb["concurrent_run"] is True
                assert "queue_wait_ms" not in rb
                ack_run(rb)
                third=executor.submit(client.post,"/v1/chat/completions",json=body(a),headers=headers)
                rc=ws.receive_json()
                assert rc["concurrent_run"] is True and rc["queue_wait_ms"]>0
                ack_run(rc,False)
                assert plane.queue_status()["reserved"]==2
                assert plane.queue_status()["prefetch_reserved"]==1
                chunk(ra,"FIRST")
                chunk(rb,"SECOND")
                finish(ra)
                ws.send_json({"type":"started","id":rc["id"]})
                chunk(rc,"THIRD")
                finish(rc)
                result_a=first.result(timeout=10)
                result_c=third.result(timeout=10)
                assert result_a.status_code==200 and "FIRST" in result_a.text
                assert result_c.status_code==200 and "THIRD" in result_c.text
                assert not second.done()
                finish(rb)
                response=second.result(timeout=10)
                assert response.status_code==200 and "SECOND" in response.text and "FIRST" not in response.text
            assert plane.queue_status()["reserved"]==0 and plane.queue_status()["prefetch_reserved"]==0


def test_v2_negotiates_without_environment_but_telemetry_alone_cannot_enable_parallel(tmp_path,monkeypatch):
    import time
    import compute_plane as plane
    monkeypatch.delenv("AIPROXY_COMPUTE_CONCURRENT_ENABLED",raising=False)
    monkeypatch.setenv("AIPROXY_COMPUTE_MULTI_RUNTIME_ENABLED","1")
    a,b="qwen35-0.8b-q4","qwen35-2b-q4"
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,"prefetch_protocol":1,
                          "runtime_protocol":1,"concurrency_protocol":2,**identity})
            assert ws.receive_json()["concurrency_protocol"]==2
            ws.send_json({"type":"telemetry","hardware":{},
                "models":{"active":a,"ready":True,"runtime_protocol":1,"max_loaded_models":2,
                          "concurrent_max":2,"concurrent_slots":2,"concurrent_ready_models":[a,b],
                          "calibrated_models":[a,b],
                          "loaded_models":[{"model":a,"ready":True},{"model":b,"ready":True}]}})
            for _ in range(100):
                conn=plane._connections.get(identity["node_id"])
                if conn and conn.parallel_slots==2:
                    break
                time.sleep(.02)
            assert conn.parallel_slots==2
            assert not plane._parallel_ready(conn,a,time.monotonic())
            assert plane._effective_parallel_slots(conn,time.monotonic())==1

def test_concurrency_mode_is_persisted_admin_only(tmp_path,monkeypatch):
    import main_impl as core
    import compute_plane as plane
    path_config=tmp_path/"proxy-config.yaml"
    path_config.write_text("providers: []\ngroups: {}\n",encoding="utf-8")
    monkeypatch.setattr(core,"CONFIG_PATH",path_config)
    with fixture_client(tmp_path,monkeypatch) as client:
        path="/admin/api/compute/concurrency"
        assert client.get(path).status_code==401
        assert client.get(path,auth=ADMIN).json()=={"mode":"auto"}
        assert client.post(path,auth=ADMIN,json={"mode":"off"}).status_code==403
        headers={"X-SimpleAI-Admin-Action":"1"}
        assert client.post(path,auth=ADMIN,headers=headers,json={"mode":"invalid"}).status_code==400
        assert client.post(path,auth=ADMIN,headers=headers,json={"mode":"off"}).json()=={"mode":"off"}
        assert core.load_config()["compute_concurrency_mode"]=="off"
        assert plane.concurrency_mode()=="off"
        assert client.post(path,auth=ADMIN,headers=headers,json={"mode":"auto"}).json()=={"mode":"auto"}


def test_worker_release_uses_both_verified_registry_platforms():
    import asyncio
    import hashlib
    import httpx
    import compute_worker_release as rel
    def encoded(obj):
        body=json.dumps(obj).encode()
        return "sha256:"+hashlib.sha256(body).hexdigest(),body
    async def run(mixed=False,broken=False):
        blobs={}
        entries=[]
        for arch in ("amd64","arm64"):
            revision="b"*40 if mixed and arch=="arm64" else "a"*40
            cd,cb=encoded({"architecture":arch,"os":"linux","config":{"Env":["WORKER_BUILD_REVISION="+revision]}})
            blobs["/blobs/"+cd]=b"{}" if broken and arch=="arm64" else cb
            md,mb=encoded({"config":{"digest":cd}})
            blobs["/manifests/"+md]=mb
            entries.append({"platform":{"os":"linux","architecture":arch},"digest":md})
        def handle(req):
            if req.url.path=="/token":
                return httpx.Response(200,json={"token":"registry-token"})
            assert req.headers["authorization"]=="Bearer registry-token"
            assert req.headers["cache-control"]=="no-cache"
            if req.url.path.endswith("/manifests/latest"):
                return httpx.Response(200,json={"manifests":entries})
            path=req.url.path.split("/v2/"+rel.REPOSITORY,1)[1]
            return httpx.Response(200,content=blobs[path])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await rel.published_revision(client)
    import pytest
    assert asyncio.run(run())=="a"*40
    with pytest.raises(rel.ReleaseMetadataError,match="revision_mismatch"):
        asyncio.run(run(mixed=True))
    with pytest.raises(rel.ReleaseMetadataError,match="digest_mismatch"):
        asyncio.run(run(broken=True))

def test_release_advisory_retries_failed_send_without_new_revision(monkeypatch):
    import asyncio
    import compute_plane as cp
    from types import SimpleNamespace
    sent=[]
    async def send(message):
        sent.append(message)
        if len(sent)==1:
            raise RuntimeError("temporary socket error")
    conn=SimpleNamespace(node_id="worker",update_capable=True,last_update_notice="",send=send)
    async def fetch():
        return "a"*40
    monkeypatch.setattr(cp,"_connections",{"worker":conn})
    monkeypatch.setattr(cp,"_latest_worker_release","")
    monkeypatch.setattr(cp,"_fetch_worker_release",fetch)
    monkeypatch.setattr(cp,"_event",lambda *a,**k:None)
    async def run():
        await cp._check_worker_release_once()
        assert conn.last_update_notice==""
        await cp._check_worker_release_once()
        assert conn.last_update_notice=="a"*40
        await cp._check_worker_release_once()
        assert len(sent)==2
    asyncio.run(run())


def test_streaming_pre_header_error_and_post_header_sse_error(tmp_path,monkeypatch):
    import time
    import compute_plane as cp
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        body={"model":"local/qwen35-0.8b-q4","stream":True,"aiproxy_visibility":"public",
              "messages":[{"role":"user","content":"test"}]}
        headers={"Authorization":"Bearer local-test-key"}
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,**identity})
            assert ws.receive_json()["type"]=="auth_ok"
            ws.send_json({"type":"telemetry","hardware":{},
                          "models":{"active":"qwen35-0.8b-q4","ready":True}})
            for _ in range(100):
                if cp.endpoints(body["model"]):
                    break
                time.sleep(.02)
            with ThreadPoolExecutor(max_workers=1) as executor:
                first=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                run=ws.receive_json()
                ws.send_json({"type":"error","id":run["id"],"error":"PRIVATE_RAW_ERROR"})
                result=first.result(timeout=10)
                assert result.status_code==502
                assert "PRIVATE_RAW_ERROR" not in result.text
                second=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                run=ws.receive_json()
                partial=b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                for chunk in (partial[:9],partial[9:],b'data: [DONE]\n\n'):
                    ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(chunk).decode()})
                ws.send_json({"type":"error","id":run["id"],"error":"PRIVATE_RAW_ERROR"})
                result=second.result(timeout=10)
                assert result.status_code==200 and "partial" in result.text
                assert '"code":"worker_error"' in result.text
                assert "[DONE]" not in result.text and "PRIVATE_RAW_ERROR" not in result.text
            assert not cp._node_reserved(identity["node_id"])


def test_live_warm_replica_beats_cold_idle_replica(monkeypatch):
    import asyncio
    import compute_plane as cp
    for name in ("_reservations","_prefetch_reservations","_parallel_reservations","_parallel_pending",
                 "_queue_waiters","_started_reservations","_lease_predictions"):
        monkeypatch.setattr(cp,name,{})
    a=cp.NodeConnection(ws=None,node_id="a",runtime_capable=True)
    b=cp.NodeConnection(ws=None,node_id="b",runtime_capable=True,resident_models=frozenset({"m"}))
    monkeypatch.setattr(cp,"_connections",{"a":a,"b":b})
    async def run():
        e,t,*_=await cp._reserve_pool([{"node_id":"a","model":"m"},{"node_id":"b","model":"m"}],
                                      timeout=1,inference=True,payload={"max_tokens":20})
        assert e["node_id"]=="b"
        cp._release("b",t)
        assert not cp._lease_predictions
        b.last_telemetry_at-=31
        e,t,*_=await cp._reserve_pool([{"node_id":"a","model":"m"},{"node_id":"b","model":"m"}],
                                      timeout=1,inference=True,payload={"max_tokens":20})
        assert e["node_id"]=="a"
        cp._release("a",t)
    asyncio.run(run())

def test_admission_shadow_and_enforce_never_require_new_env(monkeypatch):
    import asyncio
    import time
    import pytest
    import compute_plane as cp
    from collections import Counter
    config={"compute_admission_mode":"enforce"}
    monkeypatch.setattr(cp.core,"config_data",config)
    for name in ("_reservations","_prefetch_reservations","_parallel_reservations","_parallel_pending",
                 "_queue_waiters","_started_reservations","_lease_predictions"):
        monkeypatch.setattr(cp,name,{})
    monkeypatch.setattr(cp,"_queue_counts",Counter())
    conn=cp.NodeConnection(ws=None,node_id="a")
    monkeypatch.setattr(cp,"_connections",{"a":conn})
    pool=[{"node_id":"a","model":"m"}]
    async def run():
        _,t,*_=await cp._reserve_pool(pool,timeout=5,inference=True,payload={"max_tokens":400})
        now=time.monotonic()
        item=cp._lease_predictions[t]
        item["started"]=now
        conn.service_history[item["key"]]=[(now,100.)]*8
        with pytest.raises(cp.ComputeQueueError,match="predicted wait exceeded"):
            await cp._reserve_pool(pool,timeout=5,inference=True,payload={"max_tokens":20})
        assert cp._queue_counts["admission_rejected"]==1
        config["compute_admission_mode"]="shadow"
        queued=asyncio.create_task(cp._reserve_pool(pool,timeout=5,inference=True,payload={"max_tokens":20}))
        await asyncio.sleep(.02)
        assert not queued.done() and cp._queue_counts["admission_would_reject"]==2
        cp._release("a",t)
        _,next_t,*_=await asyncio.wait_for(queued,1)
        cp._release("a",next_t)
        assert not cp._queue_waiters and not cp._lease_predictions
    asyncio.run(run())


def test_prefetch_deadline_returns_http_error_without_replaying_or_cancelling_active(tmp_path,monkeypatch):
    import time
    import compute_plane as cp
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS","1")
    mid="qwen35-0.8b-q4"
    body={"model":"local/"+mid,"stream":True,"aiproxy_visibility":"public",
          "messages":[{"role":"user","content":"test"}]}
    headers={"Authorization":"Bearer local-test-key"}
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,"prefetch_protocol":1,**identity})
            assert ws.receive_json()["prefetch_protocol"]==1
            ws.send_json({"type":"telemetry","hardware":{},
                          "models":{"active":mid,"ready":True}})
            for _ in range(100):
                if cp.endpoints(body["model"]):
                    break
                time.sleep(.02)
            with ThreadPoolExecutor(max_workers=2) as executor:
                first=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                a=ws.receive_json()
                ws.send_json({"type":"accepted","id":a["id"]})
                ws.send_json({"type":"started","id":a["id"]})
                frame=b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
                ws.send_json({"type":"chunk","id":a["id"],"body":base64.b64encode(frame).decode()})
                second=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                b=ws.receive_json()
                assert b["queue_wait_ms"]>0
                ws.send_json({"type":"accepted","id":b["id"]})
                cancel=ws.receive_json()
                assert cancel=={"type":"cancel","id":b["id"]}
                ws.send_json({"type":"cancelled","id":b["id"]})
                failed=second.result(timeout=5)
                assert failed.status_code==504 and "queue start timeout" in failed.text
                assert not first.done()
                ws.send_json({"type":"chunk","id":a["id"],"body":base64.b64encode(b"data: [DONE]\n\n").decode()})
                ws.send_json({"type":"end","id":a["id"],"status":200})
                assert first.result(timeout=5).content==frame+b"data: [DONE]\n\n"
            assert not cp._node_reserved(identity["node_id"])
            assert not cp._lease_predictions

def test_measured_warm_prefetch_beats_expensive_cold_load_without_extra_pending(monkeypatch):
    import asyncio
    import time
    import compute_plane as cp
    for name in ("_reservations","_prefetch_reservations","_parallel_reservations","_parallel_pending",
                 "_queue_waiters","_started_reservations","_lease_predictions"):
        monkeypatch.setattr(cp,name,{})
    a=cp.NodeConnection(ws=None,node_id="a",runtime_capable=True,prefetch_capable=True,
                        resident_models=frozenset({"m"}))
    b=cp.NodeConnection(ws=None,node_id="b",runtime_capable=True)
    monkeypatch.setattr(cp,"_connections",{"a":a,"b":b})
    e=lambda n,load: {"node_id":n,"model":"m","compute_metrics":{"benchmark":{
                          "prompt_tps":50,"generation_tps":20,"load_seconds":load}}}
    async def run():
        payload={"max_tokens":20}
        _,token,*_=await cp._reserve_pool([e("a",0)],timeout=30,inference=True,payload=payload)
        cp._started_reservations[token]=(a,"m")
        cp._lease_predictions[token]["started"]=time.monotonic()
        cp._lease_predictions[token]["estimate"]=2.
        chosen,pending,_,prefetch,_=await cp._reserve_pool([e("b",60),e("a",0)],
                                  timeout=30,inference=True,payload=payload)
        assert chosen["node_id"]=="a" and prefetch
        chosen,other,_,prefetch,_=await cp._reserve_pool([e("b",60),e("a",0)],
                                  timeout=30,inference=True,payload=payload)
        assert chosen["node_id"]=="b" and not prefetch
        cp._release("a",pending)
        cp._release("a",token)
        cp._release("b",other)
        assert not cp._lease_predictions
    asyncio.run(run())


def test_compute_timeout_config_precedes_legacy_env(monkeypatch):
    import compute_plane as cp
    monkeypatch.delenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS",raising=False)
    monkeypatch.setattr(cp.core,"config_data",{})
    assert cp._wait_timeout()==300
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS","60")
    assert cp._wait_timeout()==60
    cp.core.config_data["compute_queue_wait_seconds"]=300
    assert cp._wait_timeout()==300
    cp.core.config_data["compute_queue_wait_seconds"]=0
    assert cp._wait_timeout()==0
    cp.core.config_data["compute_queue_wait_seconds"]=601
    assert cp._wait_timeout()==60


def test_http_heartbeat_retains_fast_failure_and_late_error(monkeypatch):
    import asyncio
    import pytest
    import compute_plane as cp
    monkeypatch.setattr(cp,"_HEARTBEAT_SECONDS",.01)
    async def fail(*args,**kwargs):
        raise cp.ComputeQueueError("wait_timeout")
    monkeypatch.setattr(cp,"forward",fail)
    async def run():
        with pytest.raises(cp.ComputeQueueError):
            await cp.forward_http({},{"stream":True})
        async def late(*args,**kwargs):
            await asyncio.sleep(.035)
            raise cp.ComputeQueueError("wait_timeout")
        monkeypatch.setattr(cp,"forward",late)
        response=await cp.forward_http({},{"stream":True})
        parts=[p async for p in response.body_iterator]
        assert parts[0]==cp._HEARTBEAT
        assert b'"code":"wait_timeout"' in parts[-1]
        assert b"[DONE]" not in b"".join(parts)
        assert response.compute_stream_error=="wait_timeout"
        assert not cp.sse_has_output(cp._HEARTBEAT)
    asyncio.run(run())


def test_heartbeat_does_not_cancel_next_frame_and_closes_on_disconnect(monkeypatch):
    import asyncio
    import compute_plane as cp
    monkeypatch.setattr(cp,"_HEARTBEAT_SECONDS",.01)
    closed=[]
    async def frames():
        try:
            await asyncio.sleep(.035)
            yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            await asyncio.sleep(10)
        finally:
            closed.append(True)
    async def fake(*args,**kwargs):
        return cp.StreamingResponse(frames(),media_type="text/event-stream")
    monkeypatch.setattr(cp,"forward",fake)
    async def run():
        res=await cp.forward_http({},{"stream":True})
        assert await anext(res.body_iterator)==cp._HEARTBEAT
        while True:
            p=await anext(res.body_iterator)
            if cp.sse_has_output(p):
                break
        assert b'"ok"' in p
        assert await anext(res.body_iterator)==cp._HEARTBEAT
        await res.body_iterator.aclose()
        assert closed==[True]
        assert res.read_task.done()
    asyncio.run(run())


def test_ram_admission_and_failure_cooldown_route_other_replica(monkeypatch):
    import asyncio
    import time
    import compute_plane as cp
    for name in ("_reservations","_prefetch_reservations","_parallel_reservations","_parallel_pending",
                 "_queue_waiters","_started_reservations","_lease_predictions"):
        monkeypatch.setattr(cp,name,{})
    m="qwen35-0.8b-q4"
    a=cp.NodeConnection(ws=None,node_id="a",reliability_capable=True)
    b=cp.NodeConnection(ws=None,node_id="b",reliability_capable=True)
    monkeypatch.setattr(cp,"_connections",{"a":a,"b":b})
    pool=[{"node_id":"a","model":m},{"node_id":"b","model":m}]
    async def run():
        a.ram_admission={m:{"state":"blocked"}}
        chosen,t,*_=await cp._reserve_pool(pool,timeout=1,inference=True,payload={})
        assert chosen["node_id"]=="b"
        cp._release("b",t)
        a.ram_admission={}
        cp._worker_failure(a,m,"ram_available",time.monotonic())
        assert a.model_failures[m][1]==1
        cp._worker_failure(a,m,"ram_available",time.monotonic())
        assert a.model_failures[m][1]==2
        chosen,t,*_=await cp._reserve_pool(pool,timeout=1,inference=True,payload={})
        assert chosen["node_id"]=="b"
        cp._release("b",t)
        a.model_failures.clear()
        a.ram_cooldown_until=0.
        a.ram_admission={m:{"state":"blocked"}}
        a.last_telemetry_at-=31
        chosen,t,*_=await cp._reserve_pool(pool,timeout=1,inference=True,payload={})
        assert chosen["node_id"]=="a"
        cp._release("a",t)
    asyncio.run(run())


def test_phase_metrics_are_bounded_and_do_not_accept_worker_queue_claims():
    import compute_plane as cp
    assert cp._safe_phase_metrics({"load_ms":23,"prepare_ms":float("inf"),"global_queue_ms":9,
                                  "storage_ms":True,"prompt_tokens":2,"raw":"secret"},worker=True)=={"load_ms":23}
    assert cp._backend_phases({"timings":{"prompt_ms":9,"predicted_ms":10,"predicted_n":3},
                               "usage":{"prompt_tokens":4,"completion_tokens":2}})=={
                                  "prompt_ms":9,"generation_ms":10,"prompt_tokens":4,"completion_tokens":2}


def test_inference_phase_audit_persists_only_allowlisted_metrics(tmp_path,monkeypatch):
    import compute_plane as cp
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        a=cp._InferenceAttempt(identity["node_id"],"qwen35-0.8b-q4","a"*32,True)
        a.phases={"global_queue_ms":42,"load_ms":12,"private":"not stored"}
        a.begin()
        a.finish("succeeded","completed")
        path="/admin/api/compute/inference-attempts?request_id="+"a"*32
        assert client.get(path).status_code==401
        result=client.get(path,auth=ADMIN).json()["attempts"]
        assert len(result)==1 and result[0]["phases"]=={"global_queue_ms":42,"load_ms":12}


def test_reliability_protocol_heartbeat_and_worker_phase_audit(tmp_path,monkeypatch):
    import time
    import compute_plane as cp
    monkeypatch.setattr(cp,"_HEARTBEAT_SECONDS",.03)
    mid="qwen35-0.8b-q4"
    body={"model":"local/"+mid,"stream":True,"aiproxy_visibility":"public",
          "messages":[{"role":"user","content":"test"}]}
    headers={"Authorization":"Bearer local-test-key"}
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,"prefetch_protocol":1,
                          "reliability_protocol":1,"prepared_protocol":1,**identity})
            auth=ws.receive_json()
            assert auth["reliability_protocol"]==1 and auth["prepared_protocol"]==1
            ws.send_json({"type":"telemetry","hardware":{},
                          "models":{"active":mid,"ready":True,
                                    "ram_admission":{mid:{"state":"warm","evictions":0,
                                                   "eviction_cost_ms":0,"required_bytes":1000000}}}})
            for _ in range(100):
                if cp.endpoints(body["model"]):
                    break
                time.sleep(.02)
            with ThreadPoolExecutor(max_workers=1) as executor:
                future=executor.submit(client.post,"/v1/chat/completions",json=body,headers=headers)
                run=ws.receive_json()
                ws.send_json({"type":"accepted","id":run["id"]})
                ws.send_json({"type":"started","id":run["id"]})
                time.sleep(.14)
                ws.send_json({"type":"phase","id":run["id"],"metrics":{
                              "prepare_ms":100,"load_ms":90,"storage_ms":8,"raw":"private"}})
                frame=b'data: {"choices":[{"delta":{"content":"OK"}}],"timings":{"prompt_ms":12,"predicted_ms":8,"predicted_n":2}}\n\n'
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(frame).decode()})
                ws.send_json({"type":"chunk","id":run["id"],"body":base64.b64encode(b"data: [DONE]\n\n").decode()})
                ws.send_json({"type":"phase","id":run["id"],"metrics":{"backend_ms":20}})
                ws.send_json({"type":"end","id":run["id"],"status":200})
                response=future.result(timeout=10)
                assert response.status_code==200
                assert response.content.count(cp._HEARTBEAT)>=2
                assert response.content.endswith(frame+b"data: [DONE]\n\n")
            audit=client.get("/admin/api/compute/inference-attempts",auth=ADMIN).json()["attempts"][0]
            assert audit["outcome"]=="succeeded"
            assert response.headers["X-Request-ID"]==audit["request_id"]
            assert audit["phases"]["load_ms"]==90
            assert audit["phases"]["backend_ms"]==20
            assert audit["phases"]["prompt_ms"]==12
            assert audit["phases"]["completion_tokens"]==2
            assert "raw" not in audit["phases"]
            assert audit["first_output_ms"]>=100
            assert not cp._node_reserved(identity["node_id"])


def test_prepared_relocation_reserves_only_warm_idle_with_measured_gain(monkeypatch):
    import asyncio
    import time
    import compute_plane as cp
    for name in ("_reservations","_prefetch_reservations","_parallel_reservations","_parallel_pending",
                 "_queue_waiters","_started_reservations","_lease_predictions"):
        monkeypatch.setattr(cp,name,{})
    a=cp.NodeConnection(ws=None,node_id="a",runtime_capable=True,prefetch_capable=True,
                        prepared_capable=True,resident_models=frozenset({"m"}))
    b=cp.NodeConnection(ws=None,node_id="b",runtime_capable=True,
                        resident_models=frozenset({"m"}))
    monkeypatch.setattr(cp,"_connections",{"a":a,"b":b})
    monkeypatch.setattr(cp,"_record",lambda n:{"revoked":False,"allow_private":True})
    monkeypatch.setattr(cp.core,"provider_cooldown_remaining",lambda *a,**kw:0)
    monkeypatch.setattr(cp.core,"provider_preflight_skip_reason",lambda *a,**kw:None)
    def endpoint(n):
        return {"node_id":n,"model":"m","compute_metrics":{"benchmark":{
                 "prompt_tps":20,"generation_tps":10,"load_seconds":3}}}
    async def run():
        payload={"max_tokens":20}
        _,active,*_=await cp._reserve_pool([endpoint("a")],timeout=300,inference=True,payload=payload)
        cp._started_reservations[active]=(a,"m")
        cp._lease_predictions[active].update(started=time.monotonic(),estimate=100.)
        _,pending,_,pre,deadline=await cp._reserve_pool([endpoint("a")],timeout=300,inference=True,payload=payload)
        assert pre
        cp._queue_waiters["older"]=(frozenset({"b"}),deadline,time.monotonic()-200)
        assert cp._reserve_relocation([endpoint("b")],"a",a,pending,payload,deadline,"private") is None
        cp._queue_waiters.clear()
        monkeypatch.setattr(cp,"_record",lambda n:{"revoked":False,"allow_private":False})
        assert cp._reserve_relocation([endpoint("b")],"a",a,pending,payload,deadline,"private") is None
        monkeypatch.setattr(cp,"_record",lambda n:{"revoked":False,"allow_private":True})
        move=cp._reserve_relocation([endpoint("b")],"a",a,pending,payload,deadline,"private")
        assert move and move[0]["node_id"]=="b" and move[-1]==deadline
        assert cp._prefetch_reservations["a"]==pending and cp._reservations["b"]==move[1]
        assert cp._reserve_relocation([endpoint("b")],"a",a,pending,payload,deadline,"private") is None
        cp._release("b",move[1])
        cp._release("a",pending)
        cp._release("a",active)
        assert not cp._lease_predictions
    asyncio.run(run())


@pytest.mark.parametrize("handoff",["retracted","denied","started","lost","timeout","cancelled"])
def test_forward_prepared_handoff_and_request_id(monkeypatch,handoff):
    """Use actual reservations, forward_http and WSS message queues."""
    import asyncio
    import time
    import compute_plane as cp
    for name in ("_reservations","_prefetch_reservations","_parallel_reservations","_parallel_pending",
                 "_queue_waiters","_started_reservations","_lease_predictions"):
        monkeypatch.setattr(cp,name,{})
    monkeypatch.setattr(cp,"_write_inference_audit",lambda *a,**kw:None)
    monkeypatch.setattr(cp,"_record",lambda n:{"revoked":False,"allow_private":True})
    monkeypatch.setattr(cp,"_model_policy",lambda:{"revision":1,"models":[]})
    monkeypatch.setattr(cp.core,"provider_cooldown_remaining",lambda *a,**kw:0)
    monkeypatch.setattr(cp.core,"provider_preflight_skip_reason",lambda *a,**kw:None)
    model="qwen35-0.8b-q4"
    a=cp.NodeConnection(ws=None,node_id="a",runtime_capable=True,prefetch_capable=True,
                        reliability_capable=True,prepared_capable=True,resident_models=frozenset({model}))
    b=cp.NodeConnection(ws=None,node_id="b",runtime_capable=True,prefetch_capable=True,
                        reliability_capable=True,prepared_capable=True,resident_models=frozenset({model}))
    monkeypatch.setattr(cp,"_connections",{"a":a,"b":b})
    def ep(n):
        return {"node_id":n,"model":model,"compute_metrics":{"benchmark":{
                 "prompt_tps":20,"generation_tps":10,"load_seconds":3}}}
    async def run():
        payload={"messages":[{"role":"user","content":"test"}],"max_tokens":20}
        _,active,*_=await cp._reserve_pool([ep("a")],timeout=300,inference=True,payload=payload)
        _,other,*_=await cp._reserve_pool([ep("b")],timeout=300,inference=True,payload=payload)
        cp._started_reservations[active]=(a,model)
        cp._lease_predictions[active].update(started=time.monotonic(),estimate=100.)
        events=[]
        async def send_a(msg):
            events.append(("a",msg["type"],msg["id"]))
            q=a.pending[msg["id"]]
            if msg["type"]=="run":
                assert msg["queue_wait_ms"]>0
                await q.put({"type":"accepted","queued":True})
                cp._release("b",other)
            elif msg["type"]=="retract":
                if handoff=="retracted":
                    await q.put({"type":"retracted"})
                elif handoff in ("denied","started"):
                    for kind in (("retract_denied","started") if handoff=="denied"
                                 else ("started","retract_denied")):
                        await q.put({"type":kind})
                    await q.put({"type":"chunk","body":base64.b64encode(b'{"choices":[{"message":{"content":"OK"}}]}').decode()})
                    await q.put({"type":"end","status":200})
                elif handoff=="lost":
                    a.closed=True
                    await q.put(cp._TRANSPORT_LOST)
                elif handoff=="cancelled":
                    asyncio.current_task().cancel()
                    await asyncio.sleep(0)
                # timeout intentionally withholds the ACK.
            elif msg["type"]=="cancel":
                await q.put({"type":"cancelled"})
            else:
                raise AssertionError(msg)
        async def send_b(msg):
            events.append(("b",msg["type"],msg["id"]))
            assert msg["type"]=="run"
            q=b.pending[msg["id"]]
            await q.put({"type":"accepted","queued":False})
            await q.put({"type":"started"})
            await q.put({"type":"chunk","body":base64.b64encode(b'{"choices":[{"message":{"content":"OK"}}]}').decode()})
            await q.put({"type":"end","status":200})
        a.send=send_a
        b.send=send_b
        selected=[]
        async def call():
            return await cp.forward_http(ep("a"),payload,request_id="f"*32,candidates=[ep("a"),ep("b")],
                                         queue_timeout=300,on_selected=lambda e:selected.append(e["node_id"]))
        if handoff in ("lost","timeout"):
            with pytest.raises(cp.ComputeInferenceError) as err:
                await call()
            assert err.value.reason==("transport_lost" if handoff=="lost" else "prepared_retract_timeout")
        elif handoff=="cancelled":
            task=asyncio.create_task(call())
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result=await call()
            assert result.status_code==200 and result.headers["X-Request-ID"]=="f"*32
        if handoff=="retracted":
            assert [(n,k) for n,k,_ in events]==[("a","run"),("a","retract"),("b","run")]
            assert events[0][2]==events[1][2] and events[2][2]!=events[0][2]
            assert selected==["a","b"]
        else:
            assert all(n=="a" for n,k,_ in events)
            assert [k for n,k,_ in events].count("run")==1
            assert selected==["a"]
        assert cp._reservations=={"a":active} and not cp._prefetch_reservations
        cp._release("a",active)
        assert not cp._lease_predictions
        assert not a.pending and not b.pending
    asyncio.run(run())


def test_rename_worker_preserves_identity_and_trust(tmp_path,monkeypatch):
    from compute_plane import _record
    with fixture_client(tmp_path,monkeypatch) as client:
        identity=enroll_node(client)
        node=identity["node_id"]
        url=f"/admin/api/compute/nodes/{node}/rename"
        before=_record(node)
        assert client.post(url,auth=ADMIN,json={"name":"New"}).status_code==403
        headers={"X-SimpleAI-Admin-Action":"1"}
        for bad in ("", " "*3,"x"*81,"bad\nname",123):
            assert client.post(url,auth=ADMIN,headers=headers,json={"name":bad}).status_code==400
        result=client.post(url,auth=ADMIN,headers=headers,json={"name":"  Vidov računalnik  "})
        assert result.status_code==200 and result.json()["name"]=="Vidov računalnik"
        after=_record(node)
        assert after["id"]==before["id"] and after["secret_hash"]==before["secret_hash"]
        assert after["allow_private"]==before["allow_private"]
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type":"auth","protocol":1,**identity})
            assert ws.receive_json()["type"]=="auth_ok"
        client.post(f"/admin/api/compute/nodes/{node}/revoke",auth=ADMIN,headers=headers)
        assert client.post(url,auth=ADMIN,headers=headers,json={"name":"Revoked"}).status_code==404


def test_worker_statistics_measured_tokens_and_last_success(tmp_path, monkeypatch):
    import time
    import main_impl as core
    import compute_plane as plane
    with fixture_client(tmp_path, monkeypatch) as client:
        node = enroll_node(client)["node_id"]
        now = time.time()
        with sqlite3.connect(str(core.DB_PATH)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(ComputeInferenceAttempts)")}
            assert "phases_json" in columns
        # Use the actual attempt helper, avoiding schema assumptions for IDs.
        with plane._db() as db:
            for i, phase in enumerate(('{"completion_tokens":42}', '{}')):
                db.execute("INSERT INTO ComputeInferenceAttempts (id,request_id,node_id,model,started_at,finished_at,outcome,reason,phases_json) VALUES (?,?,?,?,?,?,?,?,?)",
                           (f"stat-{i}",f"stat-request-{i}",node,"qwen35-0.8b-q4",now-10,now-i,"succeeded","",phase))
        stats=client.get("/admin/api/compute/inference-stats",params={"node_id":node},auth=ADMIN).json()
        assert stats["completion_tokens"] == 42
        assert stats["completion_token_samples"] == 1
        assert stats["counts"]["succeeded"] == 2
        assert stats["last_success_at"] == now
        empty=client.get("/admin/api/compute/inference-stats",params={"node_id":"missing"},auth=ADMIN).json()
        assert empty["completion_tokens"] is None and empty["last_success_at"] is None
