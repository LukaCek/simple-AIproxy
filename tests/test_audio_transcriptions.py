import sqlite3
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main_impl as impl
import audio_transcriptions


class FakeAudioClient:
    def __init__(self, fallback=False):
        self.fallback = fallback
        self.requests = []

    async def post(self, url, data=None, files=None, headers=None, timeout=None, **kwargs):
        self.requests.append({"url": url, "data": data, "files": files, "headers": headers, "timeout": timeout})
        request = httpx.Request("POST", url)
        if self.fallback and "first.local" in url:
            return httpx.Response(429, json={"error": "rate limit"}, request=request)
        text = "fallback ok" if self.fallback else "Ciao Luka"
        return httpx.Response(200, json={"text": text}, request=request)

    async def aclose(self):
        pass


def setup_key_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "app.db"
    monkeypatch.setattr(impl, "DB_PATH", db_path)
    impl.init_database()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO API_Keys (name, key, created_at) VALUES (?, ?, ?)",
            ("pinme", "proxy-key", "now"),
        )
        conn.commit()


def one_provider_config():
    return {
        "providers": [
            {
                "name": "speech",
                "url": "https://speech.local/v1",
                "api_key": "provider-key",
                "api_mode": "openai_audio_transcriptions",
                "models": ["whisper-large-v3-turbo"],
            }
        ],
        "groups": {},
    }


def two_provider_config():
    return {
        "providers": [
            {
                "name": "first",
                "url": "https://first.local/v1",
                "api_key": "one",
                "api_mode": "openai_audio_transcriptions",
                "models": ["whisper-large-v3-turbo"],
            },
            {
                "name": "second",
                "url": "https://second.local/v1",
                "api_key": "two",
                "api_mode": "openai_audio_transcriptions",
                "models": ["whisper-large-v3-turbo"],
            },
        ],
        "groups": {},
    }


def test_resolve_audio_transcription_url():
    assert audio_transcriptions.resolve_audio_transcription_url({"url": "https://example.test/v1"}) == "https://example.test/v1/audio/transcriptions"
    assert audio_transcriptions.resolve_audio_transcription_url({"url": "https://example.test"}) == "https://example.test/v1/audio/transcriptions"


def test_transcription_requires_proxy_auth(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    with TestClient(impl.app) as client:
        response = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("sample.webm", b"audio", "audio/webm")},
            data={"model": "whisper-large-v3-turbo"},
        )
    assert response.status_code == 401


def test_transcription_forwards_multipart(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeAudioClient()
    config = one_provider_config()
    with TestClient(impl.app) as client:
        monkeypatch.setattr(impl, "http_client", fake)
        impl.config_data = config
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.webm", b"fake-audio", "audio/webm")},
            data={"model": "whisper-large-v3-turbo", "language": "it", "response_format": "json"},
        )

    assert response.status_code == 200
    assert response.json() == {"text": "Ciao Luka"}
    sent = fake.requests[0]
    assert sent["url"] == "https://speech.local/v1/audio/transcriptions"
    assert sent["data"]["model"] == "whisper-large-v3-turbo"
    assert sent["data"]["language"] == "it"
    assert sent["files"]["file"] == ("sample.webm", b"fake-audio", "audio/webm")
    assert sent["headers"]["Authorization"] == "Bearer provider-key"


def test_transcription_uses_provider_key_from_env(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeAudioClient()
    config = one_provider_config()
    config["providers"][0]["api_key"] = ""
    config["providers"][0]["api_key_env"] = "TEST_STT_KEY"
    monkeypatch.setenv("TEST_STT_KEY", "env-provider-key")

    with TestClient(impl.app) as client:
        monkeypatch.setattr(impl, "http_client", fake)
        impl.config_data = config
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.webm", b"audio", "audio/webm")},
            data={"model": "whisper-large-v3-turbo"},
        )

    assert response.status_code == 200
    assert fake.requests[0]["headers"]["Authorization"] == "Bearer env-provider-key"


def test_transcription_falls_back_after_rate_limit(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    fake = FakeAudioClient(fallback=True)
    config = two_provider_config()

    with TestClient(impl.app) as client:
        monkeypatch.setattr(impl, "http_client", fake)
        impl.config_data = config
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.webm", b"audio", "audio/webm")},
            data={"model": "whisper-large-v3-turbo"},
        )

    assert response.status_code == 200
    assert response.json()["text"] == "fallback ok"
    assert [httpx.URL(item["url"]).host for item in fake.requests] == ["first.local", "second.local"]


def test_unknown_transcription_model_is_404(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    with TestClient(impl.app) as client:
        impl.config_data = one_provider_config()
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.webm", b"audio", "audio/webm")},
            data={"model": "not-configured"},
        )
    assert response.status_code == 404


def test_oversized_audio_is_413(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    monkeypatch.setattr(audio_transcriptions, "MAX_AUDIO_BYTES", 4)
    with TestClient(impl.app) as client:
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.webm", b"12345", "audio/webm")},
            data={"model": "whisper-large-v3-turbo"},
        )
    assert response.status_code == 413


def test_admin_adds_audio_provider_and_transcribes_without_changing_chat(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "providers:\n"
        "  - name: chat\n"
        "    url: https://chat.example/v1\n"
        "    models: [chat-model]\n"
        "groups: {}\n"
    )
    monkeypatch.setattr(impl, "CONFIG_PATH", config_path)
    fake = FakeAudioClient()
    admin = (impl.ADMIN_USERNAME, impl.ADMIN_PASSWORD)
    form = {
        "name": "groq-whisper",
        "base_url": "https://api.groq.com/openai/v1/audio/transcriptions",
        "api_key": "test-provider-key",
        "models": "whisper-large-v3-turbo",
    }
    admin_path = "/admin/providers/audio-transcriptions"
    with TestClient(impl.app) as client:
        monkeypatch.setattr(impl, "http_client", fake)
        assert client.post(admin_path, data=form).status_code == 401
        html = client.get("/admin/providers", auth=admin)
        assert html.status_code == 200
        assert f'action="{admin_path}"' in html.text
        added = client.post(admin_path, auth=admin, data=form, follow_redirects=False)
        assert added.status_code == 303
        assert "test-provider-key" not in added.headers["location"]
        assert client.post(admin_path, auth=admin, data=form).status_code == 400
        assert not fake.requests
        assert "test-provider-key" not in client.get("/admin/providers", auth=admin).text
        saved = impl.load_config()
        assert saved["providers"][0]["name"] == "chat"
        assert saved["providers"][0]["models"] == ["chat-model"]
        assert saved["groups"] == {}
        assert saved["providers"][1]["api_mode"] == "openai_audio_transcriptions"
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.m4a", b"fixture", "audio/mp4")},
            data={"model": "whisper-large-v3-turbo", "language": "it"},
        )
        assert response.status_code == 200
        assert response.json() == {"text": "Ciao Luka"}
    assert len(fake.requests) == 1
    assert fake.requests[0]["url"] == form["base_url"]
    assert fake.requests[0]["headers"]["Authorization"] == "Bearer test-provider-key"


def test_audio_provider_form_rejects_chat_or_secret_in_url(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    config_path = tmp_path / "config.yml"
    config_path.write_text("providers: []\ngroups: {}\n")
    monkeypatch.setattr(impl, "CONFIG_PATH", config_path)
    admin = (impl.ADMIN_USERNAME, impl.ADMIN_PASSWORD)
    with TestClient(impl.app) as client:
        for url in [
            "https://example.test/v1/chat/completions",
            "https://key:secret@example.test/v1",
            "file:///tmp/audio",
        ]:
            result = client.post(
                "/admin/providers/audio-transcriptions",
                auth=admin,
                data={"name": "speech", "base_url": url, "models": "whisper"},
            )
            assert result.status_code == 400
            assert "key:secret" not in result.text
    assert impl.load_config()["providers"] == []


@pytest.mark.asyncio
async def test_chat_health_checks_skip_audio_providers(monkeypatch):
    monkeypatch.setattr(impl, "get_providers", lambda: [
        {"name": "speech", "models": ["whisper"], "api_mode": "openai_audio_transcriptions"},
        {"name": "chat", "models": ["text"], "api_mode": "openai_chat_completions"},
    ])
    calls = []

    async def probe(name, model, prompt):
        calls.append((name, model))
        return {"success": True}

    monkeypatch.setattr(impl, "test_provider_model", probe)
    result = await impl.test_all_provider_models()
    assert result["summary"] == {"total": 1, "passed": 1, "failed": 0}
    assert calls == [("chat", "text")]


def test_admin_transcription_group_forwards_selected_models(tmp_path, monkeypatch):
    setup_key_db(tmp_path, monkeypatch)
    config_path = tmp_path / "config.yml"
    config_path.write_text("providers: []\ngroups: {}\n")
    monkeypatch.setattr(impl, "CONFIG_PATH", config_path)
    fake = FakeAudioClient(fallback=True)
    config = two_provider_config()
    config["providers"][1]["models"] = ["backup-whisper"]
    config["providers"].append({
        "name": "chat", "api_mode": "openai_chat_completions", "models": ["text"],
    })
    admin = (impl.ADMIN_USERNAME, impl.ADMIN_PASSWORD)
    origin = {"Origin": "http://testserver"}
    with TestClient(impl.app) as client:
        monkeypatch.setattr(impl, "http_client", fake)
        impl.config_data = config
        form = {
            "name": "PinME-stt", "strategy": "fallback",
            "member": ['["first","whisper-large-v3-turbo"]', '["second","backup-whisper"]'],
        }
        assert client.post("/admin/transcription-groups", auth=admin, data=form).status_code == 403
        assert client.post("/admin/transcription-groups", auth=admin, data=form, headers={
            "Origin": "https://unrelated.test",
        }).status_code == 403
        invalid = client.post("/admin/transcription-groups", auth=admin, headers=origin, data={
            **form, "member": '["chat","text"]',
        })
        assert invalid.status_code == 400
        created = client.post(
            "/admin/transcription-groups", auth=admin, headers=origin,
            data=form, follow_redirects=False,
        )
        assert created.status_code == 303
        assert impl.load_config()["transcription_groups"]["PinME-stt"]["strategy"] == "fallback"
        page = client.get("/admin/groups", auth=admin)
        assert page.status_code == 200 and "PinME-stt" in page.text
        assert "Speech-to-text groups" in page.text
        with pytest.raises(impl.HTTPException) as no_chat:
            impl.resolve_requested_model("PinME-stt")
        assert no_chat.value.status_code == 404
        response = client.post(
            "/v1/audio/transcriptions",
            headers={"Authorization": "Bearer proxy-key"},
            files={"file": ("sample.webm", b"test-audio", "audio/webm")},
            data={"model": "PinME-stt", "language": "it"},
        )
        assert response.status_code == 200
        assert [r["data"] for r in fake.requests] == [
            {"model": "whisper-large-v3-turbo", "language": "it"},
            {"model": "backup-whisper", "language": "it"},
        ]
        assert client.post("/admin/transcription-groups", auth=admin, headers=origin, data={
            **form, "strategy": "round_robin", "update": "true",
        }, follow_redirects=False).status_code == 303
        assert audio_transcriptions.resolve_audio_endpoints("PinME-stt")[0]["name"] == "first"
        assert audio_transcriptions.resolve_audio_endpoints("PinME-stt")[0]["name"] == "second"
        assert client.post("/admin/transcription-groups/delete", auth=admin, headers=origin, data={
            "name": "PinME-stt",
        }, follow_redirects=False).status_code == 303
        assert impl.load_config()["transcription_groups"] == {}


def test_empty_transcription_group_does_not_fall_through(monkeypatch):
    config = one_provider_config()
    config["transcription_groups"] = {
        "voice-test-empty": {"members": [{"provider": "removed", "model": "whisper"}]},
    }
    monkeypatch.setattr(impl, "config_data", config)
    with pytest.raises(impl.HTTPException) as unavailable:
        audio_transcriptions.resolve_audio_endpoints("voice-test-empty")
    assert unavailable.value.status_code == 503
