"""Regression coverage for account-scoped Codex models and quota routing."""
import asyncio
import json
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi import HTTPException

import main
import codex_registry as reg


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "test.db")
    main.init_database()
    reg._impl = main
    reg._original_headers = main.build_provider_headers
    reg.init_schema()
    monkeypatch.setattr(main, "http_client", None)
    with main.config_lock:
        main.config_data = {
            "providers": [
                {"name": "pro", "api_mode": "codex_responses", "oauth": True,
                 "url": "https://chatgpt.com/backend-api/codex",
                 "access_token": "test-pro", "models": ["gpt-5.6-sol"]},
                {"name": "basic", "api_mode": "codex_responses", "oauth": True,
                 "url": "https://chatgpt.com/backend-api/codex",
                 "access_token": "test-basic", "models": ["gpt-5.6-sol"]},
            ],
            "groups": {
                "codex": {"strategy": "round_robin", "members": [
                    {"provider": "pro", "model": "gpt-5.6-sol"},
                    {"provider": "basic", "model": "gpt-5.6-sol"},
                ]},
                "hermes-main": {"members": [{"group": "codex"}]},
                "gpt-5.6-sol": {"members": [
                    {"provider": "pro", "model": "gpt-5.6-sol"},
                    {"provider": "basic", "model": "gpt-5.6-sol"},
                ]},
            },
        }
    yield reg
    main.config_data = {}


def put_models(registry, provider, names):
    now = time.time()
    with registry._conn() as db:
        db.execute(
            "INSERT INTO CodexCatalogs(provider,checked_at,updated_at) VALUES (?,?,?)",
            (provider, now, now),
        )
        db.executemany(
            "INSERT INTO CodexModels(provider,slug,display_name,position,is_default)"
            "VALUES(?,?,?,?,?)",
            [(provider, name, name, i, int(i == 0)) for i, name in enumerate(names)],
        )


def test_parse_discovery_catalog_strict_and_forward_compatible():
    models = reg.parse_models({"models": [
        {"slug": "gpt-7", "display_name": "GPT 7", "is_default": True},
        {"slug": "gpt-7"}, {"slug": "hidden", "visibility": "hidden"},
        {"slug": ""}, {"other": "invalid"},
    ]})
    assert models == [{"slug": "gpt-7", "display_name": "GPT 7", "is_default": True}]
    actual = reg.parse_models({"models": [{
        "slug": "test-astra", "supported_reasoning_levels": [{"effort": "xhigh"}, {"effort": "low"}, {"effort": "private text"}],
    }]})
    assert actual[0]["reasoning_efforts"] == ["low", "xhigh"]
    with pytest.raises(ValueError):
        reg.parse_models({"error": "not authenticated"})


def test_only_supported_accounts_are_routed(registry):
    put_models(registry, "pro", ["gpt-5.6-sol", "gpt-7"])
    put_models(registry, "basic", ["gpt-6-luna"])
    assert [p["name"] for p in reg.resolve_requested_model("gpt-5.6-sol")] == ["pro"]
    assert [p["name"] for p in reg.resolve_requested_model("gpt-7")] == ["pro"]
    assert {p["name"] for p in reg.resolve_requested_model("hermes-main")} == {"pro", "basic"}
    assert {p["model"] for p in reg.resolve_requested_model("hermes-main")} == {"gpt-5.6-sol", "gpt-6-luna"}


def test_model_not_found_skips_account_but_other_account_can_work(registry):
    put_models(registry, "pro", ["gpt-5.6-sol"])
    put_models(registry, "basic", ["gpt-5.6-sol"])
    endpoint = reg.resolve_requested_model("gpt-5.6-sol")[0]
    assert reg.note_error(
        endpoint, 400, json.dumps({"error": {"code": "model_not_found"}})
    )
    remaining = reg.resolve_requested_model("gpt-5.6-sol")
    assert len(remaining) == 1
    assert remaining[0]["name"] != endpoint["name"]
    assert not reg.note_error(remaining[0], 400, '{"error":{"code":"invalid_request_error"}}')


def test_429_resets_at_persisted_until_real_reset(registry):
    put_models(registry, "pro", ["gpt-5.6-sol", "gpt-7"])
    put_models(registry, "basic", ["gpt-5.6-sol"])
    until = time.time() + 7200
    endpoint = next(p for p in reg.resolve_requested_model("gpt-5.6-sol") if p["name"] == "pro")
    assert not reg.note_error(
        endpoint, 429, json.dumps({
            "error": {"type": "usage_limit_reached", "resets_at": until}
        })
    )
    assert reg.block_until("pro", "gpt-7") >= until - 1
    assert [p["name"] for p in reg.resolve_requested_model("gpt-5.6-sol")] == ["basic"]
    with reg._conn() as db:
        db.execute("UPDATE CodexBlocks SET until_at=? WHERE provider=?", (time.time() - 1, "pro"))
    assert {p["name"] for p in reg.resolve_requested_model("gpt-5.6-sol")} == {"pro", "basic"}


@pytest.mark.asyncio
async def test_quota_retry_uses_last_breached_window_then_earliest_eligible_account(registry, monkeypatch):
    for account in ("pro", "basic"):
        put_models(registry, account, ["gpt-5.6-sol"])
    now = time.time()

    async def usage(account):
        wait = 2 * 86400 if account == "pro" else 3 * 3600
        return {"limit_reached": True, "windows": [
            {"remaining_percent": 0, "reset_at": now + 4 * 3600 if account == "pro" else now + wait,
             "window_seconds": 18000},
            {"remaining_percent": 0 if account == "pro" else 5, "reset_at": now + 2 * 86400,
             "window_seconds": 604800},
        ]}

    monkeypatch.setattr(registry, "_original_usage_fetch", usage)
    await registry.refresh_usage("pro")
    await registry.refresh_usage("basic")
    retry = registry.quota_retry_response("codex", {})
    assert retry.headers["retry-after"] == "10800"
    assert retry.quota_limit == "five_hour"
    body = json.loads(retry.body)["error"]
    assert body["retry_after_seconds"] == 10800 and body["retry_at_utc"] == retry.retry_at_utc
    assert "Earliest retry:" in body["message"] and "UTC." in body["message"]
    with main.config_lock:
        main.config_data["groups"]["codex"]["codex_use_configured_members"] = True
        main.config_data["groups"]["codex"]["members"].pop()
    retry = registry.quota_retry_response("codex", {})
    assert retry.headers["retry-after"] == "172800" and retry.quota_limit == "weekly"


def test_quota_retry_is_not_invented_when_reset_or_route_is_unknown(registry):
    put_models(registry, "pro", ["gpt-5.6-sol"])
    put_models(registry, "basic", ["gpt-5.6-sol"])
    endpoint = next(e for e in registry.resolve_requested_model("codex") if e["name"] == "pro")
    assert not registry.note_error(endpoint, 429, '{"error":{"code":"usage_limit_reached"}}')
    registry.record_block("basic", "*", "quota_reset_known", time.time() + 3600)
    assert registry.quota_retry_response("codex", {}) is None
    with registry._conn() as db:
        db.execute("DELETE FROM CodexBlocks WHERE provider='pro'")
    assert registry.quota_retry_response("codex", {}) is None
    assert registry.quota_retry_response("unknown-model", {}) is None


def restored_usage():
    return {"allowed": True, "limit_reached": False, "windows": [
        {"remaining_percent": 100, "window_seconds": 18000},
        {"remaining_percent": 100, "window_seconds": 604800},
    ]}


@pytest.mark.asyncio
async def test_usage_recovery_releases_only_prior_account_quota(registry, monkeypatch):
    for account in ("pro", "basic"):
        put_models(registry, account, ["gpt-5.6-sol", "gpt-7"])
    until = time.time() + 86400
    with registry._conn() as db:
        # Legacy production rows predate observation timestamps.
        db.execute("INSERT INTO CodexBlocks(provider,slug,reason,until_at) VALUES (?,?,?,?)",
                   ("pro", "*", "quota_reset_known", until))
    registry.record_block("basic", "*", "quota_reset_known", until)
    registry.record_block("pro", "gpt-7", "model_not_found", until)
    assert registry.quota_retry_response("codex", {}) is not None

    async def usage(account):
        assert account == "pro"
        return restored_usage()

    monkeypatch.setattr(registry, "_original_usage_fetch", usage)
    await registry.refresh_usage("pro")
    assert [endpoint["name"] for endpoint in registry.resolve_requested_model("codex")] == ["pro"]
    assert registry.quota_retry_response("codex", {}) is None
    assert registry.block_until("basic", "gpt-5.6-sol") == until
    assert registry.block_until("pro", "gpt-7") == until
    assert {m["slug"]: m["status"] for m in registry.account_view("pro")["models"]} == {
        "gpt-5.6-sol": "available", "gpt-7": "unsupported",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"allowed": False}, {"allowed": None}, {"limit_reached": True}, {"windows": []},
    {"windows": [{"remaining_percent": 0}]}, {"windows": [{"remaining_percent": None}]},
    {"additional_rate_limits": [{"windows": [{"remaining_percent": 0}]}]},
])
async def test_no_quota_release_on_incomplete_or_depleted_usage(registry, monkeypatch, overrides):
    until = time.time() + 86400
    registry.record_block("pro", "*", "quota_reset_known", until)

    async def usage(_):
        return {**restored_usage(), **overrides}

    monkeypatch.setattr(registry, "_original_usage_fetch", usage)
    await registry.refresh_usage("pro")
    assert registry.block_until("pro", "gpt-5.6-sol") == until


@pytest.mark.asyncio
async def test_in_flight_usage_cannot_clear_newer_inference_block(registry, monkeypatch):
    until = time.time() + 86400

    async def usage(_):
        registry.note_error({"name": "pro", "model": "gpt-5.6-sol", "api_mode": "codex_responses"},
                            429, json.dumps({"error": {"code": "usage_limit_reached", "resets_at": until}}))
        return restored_usage()

    monkeypatch.setattr(registry, "_original_usage_fetch", usage)
    await registry.refresh_usage("pro")
    assert registry.block_until("pro", "gpt-5.6-sol") == until


def test_no_guessed_models_without_catalog(registry):
    with pytest.raises(HTTPException) as error:
        reg.resolve_requested_model("gpt-5.6-sol")
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_catalog_refresh_and_etag_are_account_scoped(registry, monkeypatch):
    class Client:
        def __init__(self):
            self.calls = []

        async def get(self, url, *, headers, params, timeout):
            self.calls.append((url, headers, params))
            account = headers.get("Authorization")
            names = ["gpt-7", "gpt-6-luna"] if account == "Bearer test-pro" else ["gpt-6-luna"]
            request = httpx.Request("GET", url)
            return httpx.Response(200, request=request,
                json={"models": [{"slug": m} for m in names]},
                headers={"ETag": account[-4:]})

    client = Client()
    monkeypatch.setattr(main, "http_client", client)
    await asyncio.gather(reg.refresh_catalog("pro"), reg.refresh_catalog("basic"))
    assert [m["slug"] for m in reg.catalog_models("pro")] == ["gpt-7", "gpt-6-luna"]
    assert [m["slug"] for m in reg.catalog_models("basic")] == ["gpt-6-luna"]
    await reg.refresh_catalog("basic")
    assert client.calls[-1][1]["If-None-Match"] == "asic"
    assert client.calls[-1][2]["client_version"] == reg.CLIENT_VERSION


def test_live_compute_models_survive_codex_models_route_override(registry, monkeypatch):
    """Production Codex registry must retain approved/verified compute models."""
    import compute_plane
    called = []
    def compute_candidates(model):
        called.append(model)
        if model in ("local/qwen35-0.8b-q4", "local/qwen35-2b-q4"):
            return [{"name": "compute-fixture", "model": model.split("/", 1)[1]}]
        return []
    monkeypatch.setattr(compute_plane, "endpoints", compute_candidates)

    result = asyncio.run(registry.listed_models())
    ids = {item["id"] for item in result["data"]}
    assert "local/qwen35-0.8b-q4" in ids
    assert "local/qwen35-2b-q4" in ids
    assert "local/auto" in ids
    assert "local/qwen35-4b-q4" not in ids
    assert len(called) >= 4


def test_codex_model_list_hides_offline_compute_nodes(registry, monkeypatch):
    import compute_plane
    monkeypatch.setattr(compute_plane, "endpoints", lambda _mid: [])
    result = asyncio.run(registry.listed_models())
    assert not any(model["id"].startswith("local/") for model in result["data"])


def test_full_entrypoint_uses_codex_aware_compute_model_list():
    """Verify production startup in an isolated Python interpreter.

    The full pytest suite starts main_impl.app in TestClient fixtures. Importing
    full_entrypoint after that mutates middleware and fails under Starlette;
    real production startup happens in a fresh process instead.
    """
    import subprocess
    root = Path(__file__).resolve().parents[1]
    script = """
import full_entrypoint
routes = [r for r in full_entrypoint.app.router.routes
          if getattr(r, "path", None) == "/v1/models"
          and "GET" in (getattr(r, "methods", None) or set())]
assert len(routes) == 1
assert routes[0].endpoint.__name__ == "model_list"
assert "listed_models" in routes[0].endpoint.__code__.co_names
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.asyncio
async def test_stable_release_refresh_updates_account_catalogs_and_drops_old_etag(registry, monkeypatch):
    from simpleai_mcp_tools import _providers

    class Client:
        def __init__(self):
            self.release_available = False
            self.calls = []

        async def get(self, url, *, headers, timeout, params=None):
            self.calls.append((url, dict(headers), params))
            request = httpx.Request("GET", url)
            if url == reg.RELEASE_URL:
                assert "Authorization" not in headers and "ChatGPT-Account-Id" not in headers
                body = {"tag_name": "rust-v1.2.3", "prerelease": False, "draft": False}
                return httpx.Response(200 if self.release_available else 503, request=request, json=body)
            is_latest = params["client_version"] == "1.2.3"
            model = "new-model" if is_latest and headers["Authorization"] == "Bearer test-pro" else "existing-model"
            return httpx.Response(200, request=request, json={"models": [{"slug": model}]},
                                  headers={"ETag": '"new"' if is_latest else '"old"'})

    monkeypatch.setattr(reg, "CLIENT_VERSION_OVERRIDE", "")
    monkeypatch.setattr(reg, "_release_retry_at", 0.0)
    monkeypatch.setattr(main, "get_models_for_provider", lambda n: [m["slug"] for m in reg.catalog_models(n)])
    client = Client()
    monkeypatch.setattr(main, "http_client", client)
    await reg.refresh_catalogs(["pro", "basic"])
    assert reg.active_client_version() == reg.CLIENT_VERSION
    assert {p["name"]: p["models"] for p in _providers(main)} == {
        "pro": ["existing-model"], "basic": ["existing-model"],
    }

    monkeypatch.setattr(reg, "_release_retry_at", 0.0)
    client.release_available = True
    client.calls.clear()
    await reg.refresh_catalogs(["pro", "basic"])
    assert reg.active_client_version() == "1.2.3"
    account_calls = [c for c in client.calls if c[0] != reg.RELEASE_URL]
    assert len(account_calls) == 2
    assert all(c[2] == {"client_version": "1.2.3"} and "If-None-Match" not in c[1] for c in account_calls)
    assert {p["name"]: p["models"] for p in _providers(main)} == {
        "pro": ["new-model"], "basic": ["existing-model"],
    }
    assert {p["name"] for p in reg.resolve_requested_model("new-model")} == {"pro"}
    assert "new-model" in {m["id"] for m in (await reg.listed_models())["data"]}
    assert reg.account_view("pro")["catalog"]["client_version"] == "1.2.3"
    assert (await reg.refresh_client_release()) == "1.2.3"
    assert len([c for c in client.calls if c[0] == reg.RELEASE_URL]) == 1

    with reg._conn() as db:
        db.execute("UPDATE CodexClientRelease SET checked_at=1")
    monkeypatch.setattr(reg, "_release_retry_at", 0.0)
    client.release_available = False
    assert (await reg.refresh_client_release()) == "1.2.3"
    assert reg.active_client_version() == "1.2.3"


@pytest.mark.asyncio
async def test_explicit_version_pin_does_not_query_releases(registry, monkeypatch):
    monkeypatch.setattr(reg, "CLIENT_VERSION_OVERRIDE", "0.171.0")

    class Client:
        async def get(self, *args, **kwargs):
            pytest.fail("A pinned version should not fetch latest releases")

    monkeypatch.setattr(main, "http_client", Client())
    assert (await reg.refresh_client_release()) == "0.171.0"
    assert reg.active_client_version() == "0.171.0"


def test_existing_catalog_table_is_migrated_without_dropping_data(registry):
    with reg._conn() as db:
        db.execute("DROP TABLE CodexCatalogs")
        db.execute("CREATE TABLE CodexCatalogs (provider TEXT PRIMARY KEY, etag TEXT, checked_at REAL, updated_at REAL, error TEXT)")
        db.execute("INSERT INTO CodexCatalogs(provider,etag) VALUES ('pro','old-tag')")
    reg.init_schema()
    reg.init_schema()
    with reg._conn() as db:
        row = db.execute("SELECT etag,client_version FROM CodexCatalogs WHERE provider='pro'").fetchone()
    assert dict(row) == {"etag": "old-tag", "client_version": None}


def test_dynamic_codex_group_form_and_chat_request(tmp_path):
    """Run the production entrypoint without changing the app in other tests."""
    import subprocess
    root = Path(__file__).resolve().parents[1]
    script = """
import json
import sys
import time
from pathlib import Path

import httpx
import yaml
from fastapi.testclient import TestClient

import full_entrypoint
import main_impl as impl
import codex_registry as registry

tmp = Path(sys.argv[1])
impl.DB_PATH = tmp / "app.db"
impl.CONFIG_PATH = tmp / "config.yml"
astra = "gpt-6.3-astra"
legacy = "gpt-5.6-sol"
impl.config_data = {"providers": [
    {"name": name, "oauth": True, "api_mode": "codex_responses",
     "url": "https://chatgpt.com/backend-api/codex",
     "access_token": "fixture-" + name, "models": [legacy]}
    for name in ("codexLuka", "codexMateja", "vid", "unselected")
], "groups": {"codex": {"members": [{"provider": "codexLuka", "model": legacy}]}}}
impl.init_database()
registry.init_schema()
with registry._conn() as db:
    for name, slugs in (
        ("codexLuka", ["gpt-6.2-sol", astra]),
        ("codexMateja", ["gpt-6.2-astra", astra]),
        ("vid", ["gpt-6-luna"]),
        ("unselected", [astra]),
    ):
        now = time.time()
        db.execute("INSERT INTO CodexCatalogs(provider,checked_at,updated_at) VALUES (?,?,?)",
                   (name, now, now))
        db.executemany("INSERT INTO CodexModels(provider,slug,display_name,position,is_default) VALUES(?,?,?,?,?)",
                       [(name, slug, slug, i, int(i == 0)) for i, slug in enumerate(slugs)])

calls = []
wire_reasoning = []
def respond(request):
    payload = json.loads(request.content)
    calls.append((request.headers["Authorization"], payload["model"]))
    wire_reasoning.append((payload.get("reasoning"), "reasoning_effort" in payload))
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
        text='event: response.output_text.delta\\ndata: {"type":"response.output_text.delta","delta":"OK"}\\n\\n'
        'event: response.completed\\ndata: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":8,"output_tokens":5,"total_tokens":13,"output_tokens_details":{"reasoning_tokens":3}}}}\\n\\n')

# Skip lifespan tasks: only the simulated account catalog and upstream are used.
impl.http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
import quota_manager
quota_manager._service.path = str(impl.DB_PATH)
quota_manager._service.ready = True
client = TestClient(full_entrypoint.app)
auth = (impl.ADMIN_USERNAME, impl.ADMIN_PASSWORD)
key = impl.create_api_key("test")
headers = {"Authorization": f"Bearer {key}"}

page = client.get("/admin/groups", auth=auth)
assert page.status_code == 200 and astra in page.text, page.text[:300]
form = {"name": "astra-test", "member_provider": "codexLuka", "member_model": astra}
created = client.post("/admin/groups", auth=auth, data=form, follow_redirects=False)
assert created.status_code == 303, created.text
saved = client.post("/admin/groups/astra-test/save", auth=auth,
    data=dict(form, description="updated"), follow_redirects=False)
assert saved.status_code == 303, saved.text
for invalid in (dict(form, member_provider="vid"), dict(form, member_model=legacy)):
    rejected = client.post("/admin/groups/astra-test/save", auth=auth, data=invalid)
    assert rejected.status_code == 400, rejected.text

disk = yaml.safe_load(impl.CONFIG_PATH.read_text())
assert disk["providers"][0]["models"] == [legacy]
assert disk["groups"]["astra-test"]["members"] == [{"provider": "codexLuka", "model": astra}]
assert disk["groups"]["astra-test"]["description"] == "updated"
impl.reload_config()
response = client.post("/v1/chat/completions", headers=headers,
    json={"model": "astra-test", "messages": [{"role": "user", "content": "test"}]})
assert response.status_code == 200, response.text
assert response.json()["choices"][0]["message"]["content"] == "OK", response.text
assert calls == [("Bearer fixture-codexLuka", astra)], calls
assert wire_reasoning == [(None, False)]
assert not response.headers.get("x-simpleai-reasoning-effort")  # opt-in only
for stream in (False, True):
    for options, effort in (
        ({"reasoning_effort": "high"}, "high"),
        ({"reasoning_effort": "xhigh"}, "xhigh"),
        ({"reasoning": {"effort": "low"}, "reasoning_effort": "high"}, "low"),
    ):
        response = client.post("/v1/chat/completions", headers=headers, json={
            "model": "astra-test", "messages": [{"role": "user", "content": "test"}],
            "stream": stream, **options,
        })
        assert response.status_code == 200 and "OK" in response.text, response.text
        assert calls[-1] == ("Bearer fixture-codexLuka", astra)
        assert wire_reasoning[-1] == ({"effort": effort}, False), wire_reasoning

# The exact legacy built-in group in the reported screenshot behaved differently
# from a new group. Unedited legacy installs keep their automatic defaults.
assert "Currently using each account" in page.text, page.text[:300]
assert {(ep["name"], ep["model"]) for ep in impl.resolve_requested_model("codex")} == {
    ("codexLuka", "gpt-6.2-sol"), ("codexMateja", "gpt-6.2-astra"),
    ("vid", "gpt-6-luna"), ("unselected", astra),
}
saved = client.post("/admin/groups/codex/save", auth=auth, follow_redirects=False, data={
    "name": "codex", "member_provider": ["codexLuka", "codexMateja", "vid"],
    "member_model": [astra, astra, "gpt-6-luna"],
})
assert saved.status_code == 303, saved.text
impl.reload_config()
from simpleai_mcp_tools import _groups
# Startup normalization and later profile imports must not insert default members.
impl.ensure_group_member("codex", "unselected", astra)
pinned = [dict(provider=name, model=slug) for name, slug in (
    ("codexLuka", astra), ("codexMateja", astra), ("vid", "gpt-6-luna"),
)]
assert impl.config_data["groups"]["codex"]["members"] == pinned
assert impl.get_groups()[0]["codex_member_mode"] == "configured"
assert next(g for g in _groups(impl) if g["name"] == "codex")["codex_member_mode"] == "configured"
assert "This group routes only to its saved members" in client.get("/admin/groups", auth=auth).text
calls.clear()
for _ in range(3):
    response = client.post("/v1/chat/completions", headers=headers,
        json={"model": "codex", "messages": [{"role": "user", "content": "test"}]})
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "OK", response.text
assert set(calls) == {("Bearer fixture-codexLuka", astra),
                      ("Bearer fixture-codexMateja", astra), ("Bearer fixture-vid", "gpt-6-luna")}, calls
# Preserve a known per-account capability, not a model-name guess.
with registry._conn() as db:
    db.execute("UPDATE CodexModels SET reasoning_efforts=? WHERE provider='codexMateja' AND slug=?",
               (json.dumps(["low", "high", "xhigh"]), astra))
    db.execute("UPDATE CodexModels SET reasoning_efforts=? WHERE provider='codexLuka' AND slug=?",
               (json.dumps(["low"]), astra))
assert registry.catalog_models("codexMateja")[1]["reasoning_efforts"] == ["low", "high", "xhigh"]

from simpleai_mcp_tools import _logs, _attempts
def reasoning_call(stream, extra):
    return client.post("/v1/chat/completions", headers=headers, json={
        "model": "codex", "stream": stream,
        "messages": [{"role": "user", "content": "test"}], **extra,
    })

def save_policy(mode, effort):
    response = client.post("/admin/groups/codex/save", auth=auth, follow_redirects=False, data={
        "name": "codex", "strategy": "fallback", "member_provider": ["codexLuka", "codexMateja"],
        "member_model": [astra, astra], "reasoning_mode": mode, "reasoning_effort": effort,
    })
    assert response.status_code == 303, response.text
    impl.reload_config()

for stream in (False, True):
    save_policy("force", "xhigh")
    response = client.post("/v1/chat/completions",
        headers={**headers, "X-SimpleAI-Diagnostics": "reasoning"}, json={
            "model": "codex", "stream": stream,
            "messages": [{"role": "user", "content": "test"}], "reasoning_effort": "low",
        })
    assert response.headers["x-simpleai-reasoning-effort"] == "xhigh", response.headers
    assert response.status_code == 200 and "OK" in response.text, response.text
    assert calls[-1] == ("Bearer fixture-codexMateja", astra)
    assert wire_reasoning[-1] == ({"effort": "xhigh"}, False)
    log = _logs(impl, {"model": "codex", "limit": 1})[0]
    assert response.headers["x-request-id"] == log["request_id"]
    assert (log["api_key_label"], log["requested_reasoning_effort"], log["sent_reasoning_effort"],
            log["reasoning_tokens"]) == ("test", "low", "xhigh", 3), log
    details = client.get("/admin/logs/attempts", auth=auth, params={"request_id": log["request_id"]})
    attempts = details.json()["attempts"]
    assert attempts[0]["action"] == "reasoning_skip" and attempts[0]["sent_reasoning_effort"] is None, attempts
    assert attempts[1]["provider_name"] == "codexMateja" and attempts[1]["sent_reasoning_effort"] == "xhigh", attempts
    assert _attempts(impl, {"request_id": log["request_id"], "limit": 1})[0]["reasoning_tokens"] == 3

    save_policy("default", "high")
    assert reasoning_call(stream, {}).status_code == 200
    assert calls[-1] == ("Bearer fixture-codexMateja", astra)
    assert wire_reasoning[-1] == ({"effort": "high"}, False)
    assert reasoning_call(stream, {"reasoning_effort": "low"}).status_code == 200
    assert wire_reasoning[-1] == ({"effort": "low"}, False)

    save_policy("force", "max")
    before = len(calls)
    response = reasoning_call(stream, {})
    assert response.status_code == 422 and "supports reasoning effort" in response.text, response.text
    assert len(calls) == before

save_policy("passthrough", "")
assert "reasoning_policy" not in impl.config_data["groups"]["codex"]
assert reasoning_call(False, {}).status_code == 200
assert wire_reasoning[-1] == (None, False)

# Exercise the exact browser form on the production app, both job and HTML.
page = client.get("/admin/playground", auth=auth)
assert page.status_code == 200 and 'name="reasoning_effort"' in page.text and "Extra High" in page.text
for target, model in (("provider:codexMateja", astra), ("group:codex", "codex")):
    form_data = {"provider": target, "model": model, "prompt": "test", "reasoning_effort": "xhigh"}
    queued = client.post("/admin/playground/run", auth=auth, data=form_data)
    assert queued.status_code == 200, queued.text
    job_id = queued.json()["job_id"]
    assert '"reasoning_effort": "xhigh"' in queued.json()["curl_command"]
    done = client.get("/admin/playground/jobs/" + job_id, auth=auth).json()
    assert done["success"] and done["selected_reasoning"] == "xhigh", done
    assert done["sent_reasoning_effort"] == "xhigh" and done["reasoning_tokens"] == 3, done
    assert wire_reasoning[-1] == ({"effort": "xhigh"}, False)
    sync = client.post("/admin/playground", auth=auth, data=dict(form_data, reasoning_effort="low"))
    assert sync.status_code == 200, sync.text[:300]
    assert wire_reasoning[-1] == ({"effort": "low"}, False)

invalid = client.post("/admin/playground/run", auth=auth, data={
    "provider": "group:codex", "model": "codex", "prompt": "test", "reasoning_effort": "bogus",
})
assert invalid.status_code == 422, invalid.text
logs = _logs(impl, {"model": astra, "limit": 1})
assert (logs[0]["requested_reasoning_effort"], logs[0]["sent_reasoning_effort"]) == ("low", "low"), logs

# The unsaved provider test must send the native Chat Completions field.
candidate = client.post("/admin/providers/test", auth=auth, data={
    "name": "candidate", "base_url": "https://provider.test/v1", "api_key": "test",
    "models": "candidate-model", "reasoning_effort": "high",
})
assert candidate.status_code == 200 and wire_reasoning[-1] == (None, True), candidate.text

from simpleai_mcp_tools import _playground
import asyncio
result = asyncio.run(_playground(impl, full_entrypoint.app,
    {"confirm": True, "model": "codex", "prompt": "test", "reasoning_effort": "xhigh"}))
assert result["status_code"] == 200 and wire_reasoning[-1] == ({"effort": "xhigh"}, False), result

# The client sees both newly discovered and already-known quota failures as
# standard HTTP 429 before any SSE success headers, then resumes on Astra.
for path, fields in (
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "test"}]}),
):
    for stream in (False, True):
        blocked_calls = []
        now = time.time()
        def depleted(request):
            account = request.headers["Authorization"]
            assert json.loads(request.content)["model"] == astra
            blocked_calls.append(account)
            wait = 172800 if account.endswith("codexLuka") else 14400
            return httpx.Response(429, json={"error": {
                "code": "usage_limit_reached", "resets_at": now + wait,
            }})
        body = {"model": "codex", **fields, "stream": stream}
        impl.http_client = httpx.AsyncClient(transport=httpx.MockTransport(depleted))
        failed = client.post(path, headers=headers, json=body)
        assert failed.status_code == 429 and 14398 <= int(failed.headers["retry-after"]) <= 14400, failed.text
        assert failed.json()["error"]["code"] == "rate_limit_exceeded"
        assert set(blocked_calls) == {"Bearer fixture-codexLuka", "Bearer fixture-codexMateja"}, blocked_calls
        cached = client.post(path, headers=headers, json=body)
        assert cached.status_code == 429 and 14398 <= int(cached.headers["retry-after"]) <= 14400
        assert len(blocked_calls) == 2, blocked_calls
        for rejected, stage in ((failed, "after_attempts"), (cached, "before_dispatch")):
            error = rejected.json()["error"]
            assert error["retry_after_seconds"] == int(rejected.headers["retry-after"])
            assert error["quota_limit"] == "unknown" and " UTC." in error["message"]
            request_id = rejected.headers["x-request-id"]
            log = next(row for row in _logs(impl, {"limit": 5}) if row["request_id"] == request_id)
            assert log["status_code"] == 429 and log["quota_retry_stage"] == stage
            assert log["retry_after_seconds"] == error["retry_after_seconds"]
            assert log["retry_at_utc"] == error["retry_at_utc"] and log["quota_limit"] == "unknown"
            dashboard = next(row for row in impl.list_logs() if row["request_id"] == request_id)
            assert dashboard["modal_payload"]["retry_after_seconds"] == error["retry_after_seconds"]
            assert not dashboard["prompt"] and not dashboard["output"]
            attempts = _attempts(impl, {"request_id": request_id})
            if stage == "before_dispatch":
                assert not attempts and not log["provider"]
            else:
                assert len(attempts) == 2
        async def restored(account):
            assert account == "codexMateja"
            return {"allowed": True, "limit_reached": False, "windows": [
                {"remaining_percent": 100, "window_seconds": 18000},
                {"remaining_percent": 100, "window_seconds": 604800},
            ]}
        registry._original_usage_fetch = restored
        asyncio.run(registry.refresh_usage("codexMateja"))
        impl.http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        resumed = client.post(path, headers=headers, json=body)
        assert resumed.status_code == 200 and calls[-1] == ("Bearer fixture-codexMateja", astra), resumed.text
        with registry._conn() as db:
            db.execute("DELETE FROM CodexBlocks")

with registry._conn() as db:
    db.execute("DELETE FROM CodexModels WHERE provider='codexLuka' AND slug=?", (astra,))
assert {(ep["name"], ep["model"]) for ep in impl.resolve_requested_model("codex")} == {
    ("codexMateja", astra),
}
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-4000:]

@pytest.mark.asyncio
async def test_auth_failure_overrides_cached_available_quota_and_models(registry, monkeypatch):
    from fastapi.testclient import TestClient
    import codex_usage_entrypoint as usage

    put_models(registry, "pro", ["gpt-5.6-sol"])
    put_models(registry, "basic", ["gpt-5.6-sol"])

    async def current_usage(_):
        return restored_usage()

    monkeypatch.setattr(registry, "_original_usage_fetch", current_usage)
    monkeypatch.setattr(main, "save_config", lambda _: None)
    await registry.refresh_usage("pro")
    await registry.refresh_usage("basic")
    assert registry.account_view("pro")["account_status"] == "available"

    class RejectedCatalog:
        async def get(self, url, **kwargs):
            return httpx.Response(401, request=httpx.Request("GET", url), json={"error": "Unauthorized"})

    monkeypatch.setattr(main, "http_client", RejectedCatalog())
    await registry.refresh_catalog("pro")
    assert main.find_provider("pro")["oauth_reauth_required"]
    assert not main.oauth_provider_connected(main.find_provider("pro"))
    # Exercise the actual dashboard JSON route with the production cache adapter.
    monkeypatch.setattr(usage, "fetch_codex_usage", registry.cached_usage)
    usage.app.dependency_overrides[main.verify_admin] = lambda: None
    try:
        # Synchronous TestClient starts its own thread for the request.
        response = await asyncio.to_thread(TestClient(usage.app).get, "/admin/codex-usage/pro.json")
    finally:
        usage.app.dependency_overrides.pop(main.verify_admin, None)
    assert response.status_code == 200
    view = response.json()
    assert view["account_status"] == "needs_reauth" and view["needs_reauth"]
    assert view["windows"][0]["remaining_percent"] == 100
    assert view["models"][0]["status"] == "needs_reauth"
    assert registry.account_view("basic")["account_status"] == "available"
    assert [endpoint["name"] for endpoint in registry.resolve_requested_model("codex")] == ["basic"]


@pytest.mark.asyncio
async def test_legacy_catalog_401_and_unknown_usage_do_not_look_available(registry, monkeypatch):
    put_models(registry, "pro", ["gpt-5.6-sol"])
    assert registry.account_view("pro")["account_status"] == "usage_unavailable"

    async def current_usage(_):
        return restored_usage()

    monkeypatch.setattr(registry, "_original_usage_fetch", current_usage)
    await registry.refresh_usage("pro")
    with registry._conn() as db:
        db.execute("UPDATE CodexCatalogs SET error=? WHERE provider='pro'",
                   ("HTTPStatusError: Client error '401 Unauthorized' for url 'https://example.test/models'",))
    assert registry.account_view("pro")["account_status"] == "needs_reauth"
    with registry._conn() as db:
        db.execute("UPDATE CodexCatalogs SET error=NULL WHERE provider='pro'")
        db.execute("UPDATE CodexQuota SET error='TimeoutError' WHERE provider='pro'")
    assert registry.account_view("pro")["account_status"] == "usage_stale"


@pytest.mark.asyncio
async def test_plain_inference_401_only_invalidates_current_credentials(registry, monkeypatch):
    put_models(registry, "pro", ["gpt-5.6-sol"])
    monkeypatch.setattr(main, "save_config", lambda _: None)
    endpoint = main.provider_to_endpoint(main.find_provider("pro"))
    main.find_provider("pro")["access_token"] = "new-token"
    registry.note_error(endpoint, 401, "{}")
    assert not main.find_provider("pro").get("oauth_reauth_required")
    endpoint = main.provider_to_endpoint(main.find_provider("pro"))
    registry.note_error(endpoint, 401, '{"error":{"message":"Unauthorized"}}')
    assert registry.account_view("pro")["account_status"] == "needs_reauth"
    # Sign-in replaces credentials and clears the reauth flag; cached data isn't
    # enough until the next successful usage check after the real cache reset.
    main.find_provider("pro").pop("oauth_reauth_required")
    main.find_provider("pro").pop("oauth_error")
    assert registry.account_view("pro")["account_status"] == "usage_unavailable"
    async def current_usage(_):
        return restored_usage()
    monkeypatch.setattr(registry, "_original_usage_fetch", current_usage)
    await registry.refresh_usage("pro")
    assert registry.account_view("pro")["account_status"] == "available"
