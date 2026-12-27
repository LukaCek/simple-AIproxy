import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from fastapi.testclient import TestClient

import main


class FakeChatClient:
    def __init__(self):
        self.hosts = []
        self.requests = []

    def build_request(self, method, url, json=None, headers=None):
        request = httpx.Request(method, url, json=json, headers=headers)
        request.extensions["json_payload"] = json
        return request

    async def send(self, request, stream=False):
        self.hosts.append(request.url.host)
        self.requests.append(request)
        payload = {
            "id": "ok",
            "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": f"from {request.url.host}"}}],
        }
        return httpx.Response(200, json=payload, request=request)

    async def aclose(self):
        pass


class FakeResponsesClient(FakeChatClient):
    async def post(self, url, json=None, headers=None, timeout=None, data=None):
        self.hosts.append(httpx.URL(url).host)
        self.requests.append({"url": url, "json": json, "headers": headers, "data": data, "timeout": timeout})
        return httpx.Response(200, json={"output_text": "responses ok"}, request=httpx.Request("POST", url))




class FakeCloudflareResponsesClient(FakeChatClient):
    async def post(self, url, json=None, headers=None, timeout=None, data=None):
        self.hosts.append(httpx.URL(url).host)
        self.requests.append({"url": url, "json": json, "headers": headers, "data": data, "timeout": timeout})
        html = "<html><body><script>window._cf_chl_opt={};</script><span>Enable JavaScript and cookies to continue</span></body></html>"
        return httpx.Response(200, content=html.encode(), headers={"content-type": "text/html; charset=utf-8"}, request=httpx.Request("POST", url))



class FakeExpiredTokenResponsesClient(FakeChatClient):
    async def post(self, url, json=None, headers=None, timeout=None, data=None):
        self.hosts.append(httpx.URL(url).host)
        self.requests.append({"url": url, "json": json, "headers": headers, "data": data, "timeout": timeout})
        body = {"error": {"message": "Provided authentication token is expired. Please try signing in again.", "code": "token_expired"}, "status": 401}
        return httpx.Response(401, json=body, request=httpx.Request("POST", url))

class TimeoutChatClient(FakeChatClient):
    async def send(self, request, stream=False):
        self.hosts.append(request.url.host)
        self.requests.append(request)
        raise httpx.ReadTimeout("", request=request)


class TimeoutFirstThenSuccessChatClient(FakeChatClient):
    async def send(self, request, stream=False):
        self.hosts.append(request.url.host)
        self.requests.append(request)
        if len(self.requests) == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        payload = {
            "id": "ok",
            "object": "chat.completion",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": f"from {request.url.host}",
                    }
                }
            ],
        }
        return httpx.Response(200, json=payload, request=request)


def setup_key_db(tmp_path: Path, monkeypatch):
    main.provider_cooldowns.clear()
    db_path = tmp_path / "app.db"
    monkeypatch.setattr(main, "DB_PATH", db_path)
    main.init_database()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO API_Keys (name, key, created_at) VALUES (?, ?, ?)",
            ("test", "test-key", "now"),
        )
        conn.commit()


def test_resolve_endpoint_url_ollama_bare_host_uses_v1():
    assert main.resolve_endpoint_url({"url": "http://localhost:11434"}) == "http://localhost:11434/v1/chat/completions"
    assert main.resolve_endpoint_url({"url": "http://localhost:11434/v1"}) == "http://localhost:11434/v1/chat/completions"


def test_round_robin_rotates_first_provider():
    main.route_counters.clear()
    main.config_data = {"groups": {"gpt": {"strategy": "round_robin"}}}
    endpoints = [{"name": "a"}, {"name": "b"}]
    assert [e["name"] for e in main.route_endpoints("gpt", endpoints)] == ["a", "b"]
    assert [e["name"] for e in main.route_endpoints("gpt", endpoints)] == ["b", "a"]
    assert [e["name"] for e in main.route_endpoints("gpt", endpoints)] == ["a", "b"]


def test_chat_completions_uses_round_robin_between_providers(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.route_counters.clear()
    desired_config = {
        "providers": [
            {"name": "p1", "url": "http://p1.local/v1", "api_key": "k1", "models": ["m"]},
            {"name": "p2", "url": "http://p2.local/v1", "api_key": "k2", "models": ["m"]},
        ],
        "groups": {
            "gpt": {
                "strategy": "round_robin",
                "members": [
                    {"provider": "p1", "model": "m"},
                    {"provider": "p2", "model": "m"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        for _ in range(4):
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={"model": "gpt", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert response.status_code == 200
    assert fake.hosts == ["p1.local", "p2.local", "p1.local", "p2.local"]


def test_direct_provider_model_is_routable_and_logged(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.route_counters.clear()
    desired_config = {
        "providers": [
            {"name": "groq", "url": "http://groq.local/v1", "api_key": "k1", "models": ["llama-3.1-8b-instant"]},
        ],
        "groups": {},
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "llama-3.1-8b-instant", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 200
    assert fake.hosts == ["groq.local"]
    with sqlite3.connect(tmp_path / "app.db") as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT api_key_name, requested_model, provider_name, provider_model, prompt, output, first_response_ms, total_ms FROM Logs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["api_key_name"] == "test"
    assert row["requested_model"] == "llama-3.1-8b-instant"
    assert row["provider_name"] == "groq"
    assert row["provider_model"] == "llama-3.1-8b-instant"
    assert "hi" in row["prompt"]
    assert "from groq.local" in row["output"]
    assert row["first_response_ms"] is not None
    assert row["total_ms"] is not None


def test_ollama_homeassistant_payload_gets_safe_token_budget_and_keeps_thinking(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {"name": "ollamaVOBLAK", "url": "http://ollama.local/v1", "api_key": "", "models": ["gemma4:26b"]},
        ],
        "groups": {},
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "gemma4:26b", "max_tokens": 150, "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 200
    sent_payload = fake.requests[0].extensions["json_payload"]
    assert sent_payload["model"] == "gemma4:26b"
    assert sent_payload["max_tokens"] == main.MIN_COMPLETION_TOKENS
    assert "think" not in sent_payload


def test_responses_adapter_returns_chat_completion_and_sse(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeResponsesClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.route_counters.clear()
    desired_config = {
        "providers": [
            {
                "name": "codex-a",
                "url": "https://chatgpt.com/backend-api/codex",
                "api_key": "token",
                "models": ["gpt-5.5"],
                "api_mode": "codex_responses",
            }
        ],
        "groups": {"gpt-5.5": {"members": [{"provider": "codex-a", "model": "gpt-5.5"}]}},
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "gpt-5.5", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "responses ok"

        stream_response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "gpt-5.5", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert stream_response.status_code == 200
        assert "data: [DONE]" in stream_response.text

    assert fake.requests[0]["url"] == "https://chatgpt.com/backend-api/codex/responses"
    assert fake.requests[0]["json"]["input"] == [{"role": "user", "content": "hi"}]
    assert fake.requests[0]["json"]["instructions"] == "You are a helpful assistant."
    assert fake.requests[0]["json"]["store"] is False
    assert fake.requests[0]["json"]["stream"] is True
    assert fake.requests[0]["timeout"] == main.UPSTREAM_REQUEST_TIMEOUT_SECONDS


def test_responses_adapter_converts_chat_vision_parts(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeResponsesClient()
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "codex-vision",
                "url": "https://chatgpt.com/backend-api/codex",
                "api_key": "token",
                "models": ["gpt-5.5"],
                "api_mode": "codex_responses",
            }
        ],
        "groups": {
            "vision": {
                "members": [
                    {"provider": "codex-vision", "model": "gpt-5.5"}
                ]
            }
        },
    }
    image_data_url = "data:image/png;base64,iVBORw0KGgo="

    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "vision",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What is in this image?"},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": image_data_url,
                                    "detail": "high",
                                },
                            },
                        ],
                    }
                ],
            },
        )

    assert response.status_code == 200
    assert fake.requests[0]["json"]["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "What is in this image?"},
                {
                    "type": "input_image",
                    "image_url": image_data_url,
                    "detail": "high",
                },
            ],
        }
    ]


def test_responses_vision_conversion_accepts_string_url_and_is_idempotent():
    converted = main.chat_to_responses_payload(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": "https://example.com/a.png"},
                        {"type": "input_text", "text": "Already converted"},
                        {
                            "type": "input_image",
                            "image_url": "https://example.com/b.png",
                        },
                    ],
                }
            ]
        },
        "gpt-5.5",
    )

    assert converted["input"][0]["content"] == [
        {"type": "input_image", "image_url": "https://example.com/a.png"},
        {"type": "input_text", "text": "Already converted"},
        {"type": "input_image", "image_url": "https://example.com/b.png"},
    ]


def test_codex_responses_html_challenge_is_not_returned_as_success(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeCloudflareResponsesClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.route_counters.clear()
    desired_config = {
        "providers": [
            {
                "name": "codex-a",
                "url": "https://chatgpt.com/backend-api/codex",
                "api_key": "token",
                "models": ["gpt-5.5"],
                "api_mode": "codex_responses",
            }
        ],
        "groups": {},
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "gpt-5.5", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 502
    assert "Cloudflare" in response.json()["detail"]
    assert "<html" not in response.text.lower()
    with sqlite3.connect(tmp_path / "app.db") as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT status_code, error FROM Logs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status_code"] == 502
    assert "Cloudflare" in row["error"]
    assert "<html" not in row["error"].lower()


def test_codex_responses_token_expired_marks_provider_for_reauth(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "config.yml")
    fake = FakeExpiredTokenResponsesClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.route_counters.clear()
    desired_config = {
        "providers": [
            {
                "name": "codex-a",
                "url": "https://chatgpt.com/backend-api/codex",
                "api_key": "expired-token",
                "access_token": "expired-token",
                "refresh_token": "refresh-token",
                "models": ["gpt-5.5"],
                "api_mode": "codex_responses",
                "oauth": True,
            }
        ],
        "groups": {},
    }
    main.config_data = desired_config
    main.save_config(desired_config)
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "gpt-5.5", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 502
    assert "Reauthenticate" in response.json()["detail"]
    assert "token_expired" not in response.text
    provider = main.find_provider("codex-a")
    assert provider["oauth_reauth_required"] is True
    assert main.oauth_provider_connected(provider) is False
    with sqlite3.connect(tmp_path / "app.db") as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT status_code, error FROM Logs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status_code"] == 502
    assert "Reauthenticate" in row["error"]


def test_provider_timeout_logs_exception_class(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = TimeoutChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.config_data = {
        "providers": [{"name": "ollamaVOBLAK", "url": "http://ollama.local/v1", "api_key": "", "models": ["gemma4:26b"]}],
        "groups": {},
    }

    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = {
            "providers": [{"name": "ollamaVOBLAK", "url": "http://ollama.local/v1", "api_key": "", "models": ["gemma4:26b"]}],
            "groups": {},
        }
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "gemma4:26b", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 502
    with sqlite3.connect(tmp_path / "app.db") as conn:
        row = conn.execute("SELECT error, status_code FROM Logs ORDER BY id DESC LIMIT 1").fetchone()
    assert row[1] == 502
    from error_policy import stored
    assert stored(row[0]).code == "execution_uncertain"


def test_extract_response_text_from_responses_sse_prefers_delta_once():
    body = b'''event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hel","text":"hel"}\n\nevent: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"lo","text":"lo"}\n\nevent: response.completed\ndata: {"type":"response.completed","output_text":"hello"}\n\ndata: [DONE]\n\n'''
    assert main.extract_response_text_from_sse(body) == "hello"


def test_extract_response_text_from_chat_sse():
    body = b'''data: {"choices":[{"delta":{"content":"hel"}}]}\n\ndata: {"choices":[{"delta":{"content":"lo"}}]}\n\ndata: [DONE]\n\n'''
    assert main.extract_response_text_from_sse(body) == "hello"


def test_responses_adapter_accepts_top_level_and_system_instructions():
    converted = main.chat_to_responses_payload(
        {
            "model": "gpt-5.5",
            "instructions": "Top level instruction.",
            "messages": [
                {"role": "system", "content": "System instruction."},
                {"role": "user", "content": "hi"},
            ],
            "store": False,
            "max_tokens": 10,
        },
        "gpt-5.5",
    )
    assert converted["instructions"] == "Top level instruction.\nSystem instruction."
    assert converted["input"] == [{"role": "user", "content": "hi"}]
    assert converted["store"] is False
    assert "max_output_tokens" not in converted


def test_nested_group_fallback_can_reference_round_robin_group():
    main.route_counters.clear()
    main.config_data = {
        "providers": [
            {"name": "codex-a", "url": "http://codex-a.local/v1", "models": ["gpt-5.5"]},
            {"name": "codex-b", "url": "http://codex-b.local/v1", "models": ["gpt-5.5"]},
            {"name": "groq", "url": "http://groq.local/v1", "models": ["llama-3.1-8b-instant"]},
        ],
        "groups": {
            "codex-pool": {
                "strategy": "round_robin",
                "members": [
                    {"provider": "codex-a", "model": "gpt-5.5"},
                    {"provider": "codex-b", "model": "gpt-5.5"},
                ],
            },
            "groq-fast": {
                "strategy": "fallback",
                "members": [{"provider": "groq", "model": "llama-3.1-8b-instant"}],
            },
            "gpt-5.5": {
                "strategy": "fallback",
                "members": [{"group": "codex-pool"}, {"group": "groq-fast"}],
            },
        },
    }

    first = main.resolve_requested_model("gpt-5.5")
    second = main.resolve_requested_model("gpt-5.5")

    assert [(endpoint["name"], endpoint["model"]) for endpoint in first] == [
        ("codex-a", "gpt-5.5"),
        ("codex-b", "gpt-5.5"),
        ("groq", "llama-3.1-8b-instant"),
    ]
    assert [(endpoint["name"], endpoint["model"]) for endpoint in second] == [
        ("codex-b", "gpt-5.5"),
        ("codex-a", "gpt-5.5"),
        ("groq", "llama-3.1-8b-instant"),
    ]


def test_group_cycle_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "config.yml")
    main.config_data = {
        "providers": [{"name": "p", "url": "http://p.local/v1", "models": ["m"]}],
        "groups": {"a": {"members": [{"group": "b"}]}, "b": {"members": [{"provider": "p", "model": "m"}]}},
    }

    try:
        main.save_group("b", "", "fallback", [{"group": "a"}], original_name="b")
    except main.HTTPException as exc:
        assert exc.status_code == 400
        assert "cannot contain itself" in exc.detail
    else:
        raise AssertionError("Expected cycle rejection")


class SequencedChatClient(FakeChatClient):
    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)

    async def send(self, request, stream=False):
        self.hosts.append(request.url.host)
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("No fake response left for request")
        status_code, payload = self.responses.pop(0)
        return httpx.Response(status_code, json=payload, request=request)


def test_reasoning_content_unsupported_is_sanitized_and_retried(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (
                400,
                {
                    "error": {
                        "message": "'messages.2' : for 'role:assistant' the following must be satisfied[('messages.2' : property 'reasoning_content' is unsupported)]",
                        "type": "invalid_request_error",
                    }
                },
            ),
            (
                200,
                {
                    "id": "ok",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "recovered",
                            }
                        }
                    ],
                },
            ),
        ]
    )
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "groq",
                "url": "http://groq.local/v1",
                "api_key": "k1",
                "models": ["openai/gpt-oss-120b"],
            }
        ],
        "groups": {
            "free-models": {
                "strategy": "fallback",
                "members": [
                    {
                        "provider": "groq",
                        "model": "openai/gpt-oss-120b",
                    }
                ],
            }
        },
    }

    payload = {
        "model": "free-models",
        "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "do something"},
            {
                "role": "assistant",
                "content": "previous answer",
                "reasoning_content": "internal reasoning",
            },
            {"role": "user", "content": "continue"},
        ],
    }

    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json=payload,
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "recovered"
    assert fake.hosts == ["groq.local", "groq.local"]
    first_payload = fake.requests[0].extensions["json_payload"]
    second_payload = fake.requests[1].extensions["json_payload"]
    assert first_payload["messages"][2]["reasoning_content"] == "internal reasoning"
    assert "reasoning_content" not in second_payload["messages"][2]
    assert payload["messages"][2]["reasoning_content"] == "internal reasoning"


def test_413_falls_back_to_next_provider(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (
                413,
                {
                    "error": {
                        "message": "Request too large for model on tokens per minute",
                        "type": "tokens",
                        "code": "rate_limit_exceeded",
                    }
                },
            ),
            (
                200,
                {
                    "id": "ok",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "from fallback",
                            }
                        }
                    ],
                },
            ),
        ]
    )
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "groq",
                "url": "http://groq.local/v1",
                "api_key": "k1",
                "models": ["openai/gpt-oss-120b"],
            },
            {
                "name": "mistral",
                "url": "http://mistral.local/v1",
                "api_key": "k2",
                "models": ["mistral-large-latest"],
            },
        ],
        "groups": {
            "free-models": {
                "strategy": "fallback",
                "members": [
                    {"provider": "groq", "model": "openai/gpt-oss-120b"},
                    {"provider": "mistral", "model": "mistral-large-latest"},
                ],
            }
        },
    }

    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "free-models",
                "messages": [{"role": "user", "content": "large request"}],
            },
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from fallback"
    assert fake.hosts == ["groq.local", "mistral.local"]


def test_plain_400_is_returned_without_trying_next_provider(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (
                400,
                {
                    "error": {
                        "message": "Invalid tool schema",
                        "type": "invalid_request_error",
                    }
                },
            ),
            (
                200,
                {
                    "id": "unexpected",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "should not be reached",
                            }
                        }
                    ],
                },
            ),
        ]
    )
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "provider-a",
                "url": "http://provider-a.local/v1",
                "api_key": "k1",
                "models": ["m1"],
            },
            {
                "name": "provider-b",
                "url": "http://provider-b.local/v1",
                "api_key": "k2",
                "models": ["m2"],
            },
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "provider-a", "model": "m1"},
                    {"provider": "provider-b", "model": "m2"},
                ],
            }
        },
    }

    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid tool schema"
    assert fake.hosts == ["provider-a.local"]


def test_429_still_falls_back_to_next_provider(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (
                429,
                {
                    "error": {
                        "message": "rate limited",
                        "type": "rate_limit_error",
                    }
                },
            ),
            (
                200,
                {
                    "id": "ok",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "second provider",
                            }
                        }
                    ],
                },
            ),
        ]
    )
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "provider-a",
                "url": "http://provider-a.local/v1",
                "api_key": "k1",
                "models": ["m1"],
            },
            {
                "name": "provider-b",
                "url": "http://provider-b.local/v1",
                "api_key": "k2",
                "models": ["m2"],
            },
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "provider-a", "model": "m1"},
                    {"provider": "provider-b", "model": "m2"},
                ],
            }
        },
    }

    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "second provider"
    assert fake.hosts == ["provider-a.local", "provider-b.local"]


def test_preflight_skips_obviously_oversized_tpm_provider(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "limited",
                "url": "http://limited.local/v1",
                "api_key": "k1",
                "models": ["m1"],
                "model_metadata": {
                    "m1": {"context_tokens": 100000, "free_limits": {"tpm": 100}}
                },
            },
            {
                "name": "fallback",
                "url": "http://fallback.local/v1",
                "api_key": "k2",
                "models": ["m2"],
            },
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "limited", "model": "m1"},
                    {"provider": "fallback", "model": "m2"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "g",
                "messages": [{"role": "user", "content": "x" * 1200}],
            },
        )
    assert response.status_code == 200
    assert fake.hosts == ["fallback.local"]


def test_preflight_allows_small_request_to_limited_provider(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "limited",
                "url": "http://limited.local/v1",
                "api_key": "k1",
                "models": ["m1"],
                "model_metadata": {
                    "m1": {"context_tokens": 100000, "free_limits": {"tpm": 8000}}
                },
            },
            {
                "name": "fallback",
                "url": "http://fallback.local/v1",
                "api_key": "k2",
                "models": ["m2"],
            },
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "limited", "model": "m1"},
                    {"provider": "fallback", "model": "m2"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "g",
                "messages": [{"role": "user", "content": "short"}],
            },
        )
    assert response.status_code == 200
    assert fake.hosts == ["limited.local"]


def test_preflight_skips_obviously_oversized_context_provider(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeChatClient()
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {
                "name": "tiny-context",
                "url": "http://tiny.local/v1",
                "api_key": "k1",
                "models": ["m1"],
                "model_metadata": {"m1": {"context_tokens": 100}},
            },
            {
                "name": "fallback",
                "url": "http://fallback.local/v1",
                "api_key": "k2",
                "models": ["m2"],
            },
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "tiny-context", "model": "m1"},
                    {"provider": "fallback", "model": "m2"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "g",
                "messages": [{"role": "user", "content": "x" * 1200}],
            },
        )
    assert response.status_code == 200
    assert fake.hosts == ["fallback.local"]


def test_provider_attempts_link_fallback_chain_to_final_log(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (429, {"error": {"message": "rate limited"}}),
            (
                200,
                {
                    "id": "ok",
                    "object": "chat.completion",
                    "choices": [
                        {"message": {"role": "assistant", "content": "recovered"}}
                    ],
                },
            ),
        ]
    )
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {"name": "p1", "url": "http://p1.local/v1", "api_key": "k1", "models": ["m1"]},
            {"name": "p2", "url": "http://p2.local/v1", "api_key": "k2", "models": ["m2"]},
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "p1", "model": "m1"},
                    {"provider": "p2", "model": "m2"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200
    with sqlite3.connect(tmp_path / "app.db") as conn:
        conn.row_factory = sqlite3.Row
        attempts = conn.execute(
            "SELECT request_id, attempt_no, provider_name, status_code, action "
            "FROM ProviderAttempts ORDER BY attempt_no"
        ).fetchall()
        final_log = conn.execute(
            "SELECT request_id, provider_name, status_code FROM Logs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert [(row["attempt_no"], row["provider_name"], row["status_code"], row["action"]) for row in attempts] == [
        (1, "p1", 429, "fallback"),
        (2, "p2", 200, "success"),
    ]
    assert attempts[0]["request_id"] == attempts[1]["request_id"]
    assert final_log["request_id"] == attempts[0]["request_id"]
    assert final_log["provider_name"] == "p2"
    assert final_log["status_code"] == 200


def test_provider_attempts_record_sanitized_retry(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (400, {"error": {"message": "property 'reasoning_content' is unsupported"}}),
            (
                200,
                {
                    "id": "ok",
                    "object": "chat.completion",
                    "choices": [
                        {"message": {"role": "assistant", "content": "recovered"}}
                    ],
                },
            ),
        ]
    )
    monkeypatch.setattr(main, "http_client", fake)
    desired_config = {
        "providers": [
            {"name": "groq", "url": "http://groq.local/v1", "api_key": "k", "models": ["m"]}
        ],
        "groups": {},
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "m",
                "messages": [
                    {"role": "assistant", "content": "x", "reasoning_content": "secret"},
                    {"role": "user", "content": "continue"},
                ],
            },
        )
    assert response.status_code == 200
    with sqlite3.connect(tmp_path / "app.db") as conn:
        rows = conn.execute(
            "SELECT attempt_no, status_code, action FROM ProviderAttempts ORDER BY attempt_no"
        ).fetchall()
    assert rows == [(1, 400, "retry_sanitized"), (2, 200, "success")]


def test_init_database_migrates_request_id_and_provider_attempts(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE Logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    monkeypatch.setattr(main, "DB_PATH", db_path)
    main.init_database()
    with sqlite3.connect(db_path) as conn:
        log_columns = {row[1] for row in conn.execute("PRAGMA table_info(Logs)")}
        attempt_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ProviderAttempts'"
        ).fetchone()
    assert "request_id" in log_columns
    assert attempt_table == ("ProviderAttempts",)


def test_log_output_ignores_reasoning_only_sse_chunks():
    body = b'''data: {"choices":[{"delta":{"role":"assistant"}}]}\n\ndata: {"choices":[{"delta":{"reasoning":"private chain"}}]}\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'''
    assert main.extract_output_from_body(body, "text/event-stream") == ""


def test_log_output_keeps_content_but_not_reasoning_json():
    body = b'''data: {"choices":[{"delta":{"reasoning":"private chain"}}]}\n\ndata: {"choices":[{"delta":{"content":"hello "}}]}\n\ndata: {"choices":[{"delta":{"content":"world"}}]}\n\ndata: [DONE]\n\n'''
    output = main.extract_output_from_body(body, "text/event-stream")
    assert output == "hello world"
    assert "reasoning" not in output
    assert "choices" not in output


def test_log_output_summarizes_tool_call_without_arguments_blob():
    body = b'''data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"ping","arguments":""}}]}}]}\n\ndata: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\\"value\\\":1}"}}]}}]}\n\ndata: [DONE]\n\n'''
    assert main.extract_output_from_body(body, "text/event-stream") == "[tool_calls: ping]"


def test_log_output_nonstream_reasoning_only_is_empty():
    body = b'{"choices":[{"message":{"role":"assistant","content":null,"reasoning_content":"private"}}]}'
    assert main.extract_output_from_body(body, "application/json") == ""


def test_429_cooldown_skips_provider_on_next_request(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = SequencedChatClient(
        [
            (429, {"error": {"message": "rate limited"}}),
            (
                200,
                {
                    "id": "first-fallback",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "fallback one"}}],
                },
            ),
            (
                200,
                {
                    "id": "second-fallback",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "fallback two"}}],
                },
            ),
        ]
    )
    desired_config = {
        "providers": [
            {"name": "limited", "url": "http://limited.local/v1", "api_key": "k1", "models": ["m1"]},
            {"name": "fallback", "url": "http://fallback.local/v1", "api_key": "k2", "models": ["m2"]},
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "limited", "model": "m1"},
                    {"provider": "fallback", "model": "m2"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        first = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "one"}]},
        )
        second = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "two"}]},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert fake.hosts == ["limited.local", "fallback.local", "fallback.local"]
    with sqlite3.connect(tmp_path / "app.db") as conn:
        actions = [
            row[0]
            for row in conn.execute(
                "SELECT action FROM ProviderAttempts ORDER BY id"
            ).fetchall()
        ]
    assert actions == ["fallback", "success", "cooldown_skip", "success"]


def test_timeout_cooldown_skips_provider_on_next_request(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = TimeoutFirstThenSuccessChatClient()
    desired_config = {
        "providers": [
            {"name": "slow", "url": "http://slow.local/v1", "api_key": "k1", "models": ["m1"]},
            {"name": "fallback", "url": "http://fallback.local/v1", "api_key": "k2", "models": ["m2"]},
        ],
        "groups": {
            "g": {
                "strategy": "fallback",
                "members": [
                    {"provider": "slow", "model": "m1"},
                    {"provider": "fallback", "model": "m2"},
                ],
            }
        },
    }
    main.config_data = desired_config
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config
        first = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "one"}]},
        )
        second = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={"model": "g", "messages": [{"role": "user", "content": "two"}]},
        )

    assert first.status_code == 502
    assert first.json()["error"]["code"] == "execution_uncertain"
    assert second.status_code == 200
    assert fake.hosts == ["slow.local", "fallback.local"]
    assert main.provider_cooldown_remaining({"name": "slow", "model": "m1"}) > 0


def test_retry_after_header_controls_rate_limit_cooldown():
    main.provider_cooldowns.clear()
    endpoint = {"name": "limited", "model": "m1"}
    response = httpx.Response(
        429,
        headers={"retry-after": "120"},
        request=httpx.Request("POST", "https://example.test"),
    )
    seconds = main.apply_provider_cooldown_from_response(endpoint, response)
    remaining = main.provider_cooldown_remaining(endpoint)
    assert seconds == 120
    assert 119 <= remaining <= 120
    main.provider_cooldowns.clear()


def test_413_does_not_put_provider_on_cooldown():
    main.provider_cooldowns.clear()
    endpoint = {"name": "limited", "model": "m1"}
    response = httpx.Response(
        413,
        request=httpx.Request("POST", "https://example.test"),
    )
    seconds = main.apply_provider_cooldown_from_response(endpoint, response)
    assert seconds == 0
    assert main.provider_cooldown_remaining(endpoint) == 0


def test_expired_provider_cooldown_is_removed():
    main.provider_cooldowns.clear()
    endpoint = {"name": "limited", "model": "m1"}
    key = main.provider_cooldown_key(endpoint)
    main.provider_cooldowns[key] = main.time.monotonic() - 1
    assert main.provider_cooldown_remaining(endpoint) == 0
    assert key not in main.provider_cooldowns



def test_circuit_shadow_never_changes_real_admission(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import circuit_breaker as cb
    import main_impl as core

    setup_key_db(tmp_path, monkeypatch)

    class ShadowClient(FakeChatClient):
        async def send(self, request, stream=False):
            if request.extensions["json_payload"].get("stream"):
                self.hosts.append(request.url.host)
                self.requests.append(request)
                return httpx.Response(
                    200,
                    content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
                    headers={"content-type":"text/event-stream"},
                    request=request,
                )
            return await super().send(request, stream=stream)

    fake=ShadowClient()
    desired_config={
        "providers":[{"name":"p","url":"http://p.local/v1","api_key":"k","models":["m"]}],
        "groups":{"g":{"strategy":"fallback","members":[{"provider":"p","model":"m"}]}},
    }
    # The shadow circuit is OPEN but the legacy cooldown store is empty.
    # Neither streaming nor non-streaming may be denied by the simulation.
    engine=cb.Engine()
    ticket=engine.start(("p","m"))
    engine.finish(ticket,"rate_limited",retry_hint="600")
    service=SimpleNamespace(ready=True,path=str(core.DB_PATH),core=core,engine=engine,observer_errors=0)
    with TestClient(main.app) as client:
        monkeypatch.setattr(cb,"_service",service)
        monkeypatch.setattr(main,"http_client",fake)
        main.config_data=desired_config
        for stream in (False,True):
            result=client.post("/v1/chat/completions",
                headers={"Authorization":"Bearer test-key"},
                json={"model":"g","stream":stream,"messages":[{"role":"user","content":"test"}]})
            assert result.status_code==200,result.text
            if stream:
                assert "[DONE]" in result.text
        assert fake.hosts==["p.local","p.local"]
        assert engine.states[("p","m")].would_block==2
        assert engine.states[("p","m")].phase=="open"
        assert service.observer_errors==0



def test_quota_observer_does_not_block_json_or_sse(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import main_impl as core
    import quota_manager as quota

    setup_key_db(tmp_path, monkeypatch)
    class UsageClient(FakeChatClient):
        async def send(self, request, stream=False):
            self.hosts.append(request.url.host)
            self.requests.append(request)
            if request.extensions["json_payload"].get("stream"):
                return httpx.Response(200,request=request,headers={"content-type":"text/event-stream"},
                    content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: {"choices":[],"usage":{"total_tokens":7}}\n\ndata: [DONE]\n\n')
            return httpx.Response(200,request=request,json={"choices":[{"message":{"content":"ok"}}],"usage":{"total_tokens":5}})
    fake=UsageClient()
    config={"providers":[{"name":"p","url":"http://p.local/v1","api_key":"k","models":["m"]}],
            "groups":{"g":{"strategy":"fallback","members":[{"provider":"p","model":"m"}]}}}
    ledger=quota.Ledger()
    service=SimpleNamespace(ready=True,path=str(core.DB_PATH),core=core,ledger=ledger,errors=0)
    with TestClient(main.app) as client:
        monkeypatch.setattr(quota,"_service",service)
        monkeypatch.setattr(main,"http_client",fake)
        main.config_data=config
        for stream in (False,True):
            result=client.post("/v1/chat/completions",headers={"Authorization":"Bearer test-key"},
                               json={"model":"g","stream":stream,"messages":[{"role":"user","content":"test"}]})
            assert result.status_code==200,result.text
            if stream:
                assert "[DONE]" in result.text
        assert fake.hosts==["p.local","p.local"]
        assert not ledger.active
        assert ledger.window(("p","m"),60,quota.time.time())["reported_tokens"]==12
        assert service.errors==0



def test_adaptive_shadow_preserves_stream_and_json_order(tmp_path, monkeypatch):
    import adaptive_router as ar
    import main_impl as core

    setup_key_db(tmp_path, monkeypatch)

    class ShadowClient(FakeChatClient):
        async def send(self, request, stream=False):
            if request.extensions["json_payload"].get("stream"):
                self.hosts.append(request.url.host)
                self.requests.append(request)
                return httpx.Response(200,request=request,headers={"content-type":"text/event-stream"},
                    content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
            return await super().send(request, stream=stream)

    fake=ShadowClient()
    desired_config={
        "providers":[{"name":"p1","url":"http://p1.local/v1","api_key":"k1","models":["m"]},
                     {"name":"p2","url":"http://p2.local/v1","api_key":"k2","models":["m"]}],
        "groups":{"g":{"strategy":"fallback","members":[{"provider":"p1","model":"m"},{"provider":"p2","model":"m"}]}},
    }
    observer=ar.Observer(core)
    observer.disabled=False
    health={("p1","m"):{"score":10,"effective_attempts":100},
            ("p2","m"):{"score":99,"effective_attempts":100}}
    monkeypatch.setattr(ar,"signals",lambda *args:(health,{},{},{}))
    with TestClient(main.app) as client:
        monkeypatch.setattr(ar,"_service",observer)
        monkeypatch.setattr(main,"http_client",fake)
        main.config_data=desired_config
        for stream in (False,True):
            result=client.post("/v1/chat/completions",headers={"Authorization":"Bearer test-key"},
                               json={"model":"g","stream":stream,"messages":[{"role":"user","content":"test"}]})
            assert result.status_code==200,result.text
            if stream:
                assert "[DONE]" in result.text
        assert fake.hosts==["p1.local","p1.local"]
        assert observer.status()["decisions"]==2
        assert observer.status()["different_suggestion"]==2
        for d in observer.read()["recent"]:
            assert d["suggested"]["provider"]=="p2"
            assert d["actual_last_recorded"]["provider"]=="p1"
        assert observer.status()["observer_errors"]==0


def test_provider_retry_after_pass_through(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    class RateLimited(FakeChatClient):
        async def send(self, request, stream=False):
            self.hosts.append(request.url.host)
            if request.url.host == "success.local":
                return httpx.Response(200, json={"choices": [{"message": {
                    "role": "assistant", "content": "fallback"
                }}]}, request=request)
            headers = {}
            if request.url.host == "long.local":
                headers["Retry-After"] = "900"
            elif request.url.host == "short.local":
                headers["Retry-After"] = "300"
            elif request.url.host == "date.local":
                headers["Retry-After"] = format_datetime(
                    datetime.now(UTC) + timedelta(seconds=240), usegmt=True
                )
            elif request.url.host == "bad.local":
                headers["Retry-After"] = "not-a-delay"
            return httpx.Response(429, json={"error": {"message": "limited"}},
                                  headers=headers, request=request)

    setup_key_db(tmp_path, monkeypatch)
    names = ("long", "short", "date", "bad", "none", "success")
    members = lambda *selected: [{"provider": name, "model": name} for name in selected]
    desired_config = {
        "providers": [{"name": name, "url": f"http://{name}.local/v1", "models": [name]}
                      for name in names],
        "groups": {
            name: {"strategy": "fallback", "members": members(*selected)}
            for name, selected in {
                "limits": ("long", "short"), "date-only": ("date",),
                "bad-only": ("bad",), "none-only": ("none",),
                "fallback-ok": ("short", "success")
            }.items()
        },
    }
    fake = RateLimited()
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "http_client", fake)
        main.config_data = desired_config

        def post(model, stream):
            return client.post("/v1/chat/completions",
                               headers={"Authorization": "Bearer test-key"},
                               json={"model": model, "stream": stream,
                                     "messages": [{"role": "user", "content": "hi"}]})

        for stream in (False, True):
            main.provider_cooldowns.clear()
            for model, low, high in (("limits", 295, 300), ("date-only", 235, 240)):
                response = post(model, stream)
                assert response.status_code == 429
                assert low <= int(response.headers["Retry-After"]) <= high
                attempts = len(fake.hosts)
                response = post(model, stream)
                assert response.status_code == 429
                assert low <= int(response.headers["Retry-After"]) <= high
                assert len(fake.hosts) == attempts
            for model in ("bad-only", "none-only"):
                response = post(model, stream)
                assert response.status_code == 502
                assert "Retry-After" not in response.headers
            assert post("fallback-ok", stream).status_code == 200
