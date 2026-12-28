"""Passive diagnostics: real resolvers, fake providers, no upstream requests."""
import copy
import json
import time

import pytest

import codex_registry as registry
import compute_plane as compute
import main_impl as core
import routing_health as health
import simpleai_mcp_tools as mcp_tools


def provider(name, mode="openai_chat_completions", model="m", **extra):
    return {"name": name, "url": "https://fake.example.invalid/v1", "api_mode": mode,
            "models": [model], "api_key": "test-key-not-for-output", **extra}


def member(name, model="m"):
    return {"provider": name, "model": model}


def group(*members):
    return {"members": list(members), "strategy": "round_robin"}


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "proxy.db")
    monkeypatch.setattr(core, "BASE_DIR", tmp_path)
    monkeypatch.setattr(core, "config_data", {"providers": [], "groups": {}, "transcription_groups": {}})
    monkeypatch.setattr(core, "http_client", None)
    monkeypatch.setattr(core, "route_counters", {})
    monkeypatch.setattr(core, "provider_cooldowns", {})
    for key in ("_connections", "_reservations", "_prefetch_reservations",
                "_parallel_reservations", "_parallel_pending"):
        monkeypatch.setattr(compute, key, {})
    monkeypatch.setattr(registry, "_impl", core)
    monkeypatch.setattr(health, "_service", None)
    core.init_database()
    registry.init_schema()
    compute._setup()
    # Any later call to schema initialization would violate passive compute inspection.
    monkeypatch.setattr(compute, "_setup", lambda: pytest.fail("inspection tried to initialize compute"))
    return core.config_data


def results():
    return {(i["kind"], i["name"]): i for i in health.inspect(core, compute)["groups"]}


def status(row, visibility="private"):
    return row["profiles"][visibility]["status"]


def codes(row, visibility="private"):
    return {f["code"] for f in row["issues"] + row["profiles"][visibility]["issues"]}


def test_group_graph_stays_read_only(state):
    state["providers"] = [provider("a", model_metadata={"m": {"capabilities": ["text", "tools"]}}),
                          provider("b")]
    state["groups"] = {
        "empty": group(),
        "valid": group(member("a"), member("b")),
        "nested": group({"group": "valid"}, {"group": "valid"}),
        "partial": group(member("a"), member("missing")),
        "missing": group({"group": "not-configured"}),
        "loop": group({"group": "loop"}),
        "malformed": {"members": "not a list"},
        "unknown-model": group(member("a", "not-advertised")),
    }
    before = copy.deepcopy(state)
    core.route_counters["valid"] = 4
    observed = results()
    g = lambda name: observed["chat", name]
    assert status(g("valid")) == "READY"
    assert g("valid")["profiles"]["private"]["ready"] == 2
    assert g("valid")["profiles"]["private"]["candidates"][0]["capabilities"]["tools"] is True
    assert status(g("nested")) == "READY"
    assert g("nested")["profiles"]["private"]["ready"] == 2  # shared runtime deduplication
    assert status(g("partial")) == "DEGRADED"
    assert "missing_provider" in codes(g("partial"))
    assert status(g("empty")) == status(g("missing")) == status(g("loop")) == status(g("malformed")) == "INVALID"
    assert "group_cycle" in codes(g("loop"))
    assert status(g("unknown-model")) == "UNKNOWN"
    assert state == before
    assert core.route_counters == {"valid": 4}
    payload = json.dumps(observed["chat", "valid"])
    assert "test-key-not-for-output" not in payload and "fake.example.invalid" not in payload


def test_transcription_is_independent_and_no_rotation(state):
    state["providers"] = [provider("stt-a", health.AUDIO_MODE), provider("stt-b", health.AUDIO_MODE)]
    state["transcription_groups"] = {"voice": group(member("stt-a"), member("stt-b")),
                                     "bad": group(member("stt-a", "other"))}
    state["groups"] = {"voice": group(member("stt-a"))}
    core.route_counters[("transcription", "voice")] = 2
    r = results()
    assert status(r["transcription", "voice"]) == "READY"
    assert status(r["transcription", "bad"]) == "UNAVAILABLE"
    assert status(r["chat", "voice"]) == "UNAVAILABLE"
    assert "capability_mismatch" in codes(r["chat", "voice"])
    assert core.route_counters == {("transcription", "voice"): 2}


def put_catalog(name, models, age=0):
    with core.get_db_connection() as db:
        db.execute("INSERT INTO CodexCatalogs(provider,checked_at,updated_at) VALUES (?,?,?)",
                   (name, time.time(), time.time()-age))
        db.executemany("INSERT INTO CodexModels(provider,slug,display_name,position,is_default) VALUES(?,?,?,?,?)",
                       [(name,m,m,i,int(i==0)) for i,m in enumerate(models)])


def test_codex_catalog_freshness_and_auth(state):
    state["providers"] = [
        provider("fresh", "codex_responses", "legacy", oauth=True, access_token="synthetic"),
        provider("stale", "codex_responses", oauth=True, access_token="synthetic"),
        provider("reauth", "codex_responses", oauth=True, oauth_reauth_required=True),
    ]
    put_catalog("fresh", ["dynamic"])
    put_catalog("stale", ["m"], age=registry.CATALOG_STALE_SECONDS+10)
    put_catalog("reauth", ["m"])
    state["groups"] = {"codex": group(), "dynamic": group(member("fresh", "dynamic")),
                       "missing": group(member("fresh", "legacy")),
                       "stale": group(member("stale")),
                       "reauth": group(member("reauth")),
                       "partial": group(member("fresh", "dynamic"), member("reauth"))}
    r = results()
    g = lambda name: r["chat", name]
    assert status(g("codex")) == "DEGRADED"
    assert status(g("dynamic")) == "READY"
    assert status(g("missing")) == "UNAVAILABLE"
    assert status(g("stale")) == "UNKNOWN"
    assert status(g("reauth")) == "UNAVAILABLE"
    assert status(g("partial")) == "DEGRADED"
    assert "oauth_reauth_required" in codes(g("partial"))


def add_node(node_id, trust, model):
    with compute._db() as db:
        db.execute("INSERT INTO ComputeNodes(id,name,secret_hash,allow_private,models_json,last_seen,created_at) VALUES(?,?,?,?,?,?,?)",
                   (node_id, node_id, "fake-hash", int(trust),
                    json.dumps({"active": model, "ready": True, "capabilities": {model: {"status": "supported"}}}),
                    int(time.time()), int(time.time())))
    conn = compute.NodeConnection(ws=None, node_id=node_id, legacy_ready_model=model)
    compute._connections[node_id] = conn
    return conn


def test_compute_privacy_busy_stale_and_offline(state):
    model = next(iter(compute.CATALOG))
    trusted = add_node("trusted", True, model)
    add_node("public", False, model)
    state["groups"] = {"best-local": group(member("compute", "local/"+model)),
                       "hermes-main": group({"group": "best-local"})}
    def hermes():
        return results()["chat", "hermes-main"]
    r = hermes()
    assert r["queue_wait_seconds"] == 600
    assert r["profiles"]["private"]["ready"] == 1
    assert r["profiles"]["public"]["ready"] == 2
    assert status(r) == "READY"
    assert "privacy_restricted" in codes(r)
    compute._reservations["trusted"] = "busy"
    r = hermes()
    assert status(r) == "WAITING" and status(r,"public") == "READY"
    state["routing_preferences"] = {"hermes-main": {"max_queue_wait_seconds": 0}}
    assert status(hermes()) == "UNAVAILABLE"
    state.pop("routing_preferences")
    compute._reservations.clear()
    trusted.last_telemetry_at -= 45
    assert status(hermes()) == "UNKNOWN"
    trusted.last_telemetry_at = time.monotonic()
    compute._connections.pop("trusted")
    assert status(hermes()) == "UNAVAILABLE" and status(hermes(),"public") == "READY"
    compute._connections.clear()
    assert status(hermes()) == "UNAVAILABLE"
    assert "no_eligible_worker" in codes(hermes())


def test_cooldown_does_not_prune_or_rotate(state):
    state["providers"] = [provider("a"), provider("b")]
    state["groups"] = {"g": group(member("a"), member("b"))}
    core.provider_cooldowns.update({"a::m":time.monotonic()+999, "b::m":time.monotonic()-1})
    prior = dict(core.provider_cooldowns)
    row = results()["chat", "g"]
    assert status(row) == "DEGRADED"
    assert "provider_cooldown" in codes(row)
    assert core.provider_cooldowns == prior


@pytest.mark.asyncio
async def test_mcp_overview_and_detail_readonly(state):
    state["providers"] = [provider("a")]
    state["groups"] = {"example": group(member("a"))}
    for name in ("list_group_health", "get_group_health"):
        assert mcp_tools.TOOL_BY_NAME[name]["annotations"]["readOnlyHint"]
        assert not mcp_tools.TOOL_BY_NAME[name]["annotations"]["openWorldHint"]
    overview = await mcp_tools.execute("list_group_health", {}, None)
    assert overview["total_groups"] == 1
    assert overview["groups"][0]["profiles"]["private"]["status"] == "READY"
    assert "candidates" not in overview["groups"][0]["profiles"]["private"]
    detail = await mcp_tools.execute("get_group_health", {"group":"example"}, None)
    assert detail["group"]["profiles"]["private"]["candidates"][0]["provider"] == "a"
    assert "test-key-not-for-output" not in json.dumps(detail)
    with pytest.raises(ValueError):
        await mcp_tools.execute("get_group_health", {"group":"missing"}, None)


def test_admin_endpoint_auth_and_read_only(state, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from jinja2 import Environment, FileSystemLoader
    monkeypatch.setattr(core, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(core, "ADMIN_PASSWORD", "test-password")
    monkeypatch.setattr(core, "app", FastAPI())
    state["groups"] = {"empty": group()}
    health.install(core, compute)
    with TestClient(core.app) as client:
        assert client.get("/admin/api/routing-health").status_code == 401
        r = client.get("/admin/api/routing-health", auth=("admin","test-password"))
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.json()["groups"][0]["profiles"]["public"]["status"] == "INVALID"
        assert client.post("/admin/api/routing-health", auth=("admin","test-password")).status_code == 405
    html = Environment(loader=FileSystemLoader("templates")).get_template("_routing_health.html").render()
    assert "Routing health" in html and "textContent" in html and "setInterval(check, 60000)" in html


def test_source_restriction_and_graph_limit(state):
    state["providers"] = [provider("a")]
    state["groups"] = {"cloud": group(member("a"))}
    state["routing_preferences"] = {"cloud": {"provider_selection": "worker_only"}}
    r = results()["chat", "cloud"]
    assert status(r) == "UNAVAILABLE"
    assert "source_restricted" in codes(r)
    for i in range(health.MAX_DEPTH+1):
        state["groups"]["g"+str(i)] = group({"group":"g"+str(i+1)})
    r = results()["chat", "g0"]
    assert status(r) == "INVALID"
    assert "graph_limit" in codes(r)


def test_managed_registry_stale_and_missing_credentials(state):
    state["providers"] = [provider("managed", managed_by="free-registry"),
                          {**provider("missing", managed_by="free-registry"), "api_key":""}]
    state["groups"] = {"stale": group(member("managed")), "missing": group(member("missing"))}
    r = results()
    assert status(r["chat","stale"]) == "UNKNOWN"
    assert "registry_stale" in codes(r["chat","stale"])
    assert "credential_missing" in codes(r["chat","missing"])
    from free_model_registry import cache_path
    cache = cache_path(core.BASE_DIR)
    cache.parent.mkdir(parents=True,exist_ok=True)
    cache.write_text("{}")
    r = results()
    assert status(r["chat","stale"]) == "READY"
    assert status(r["chat","missing"]) == "UNAVAILABLE"
