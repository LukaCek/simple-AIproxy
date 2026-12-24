import json
import sqlite3
import struct
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audio_speech
import main_impl as impl
import speech_config

KEY = "client-secret"
UPSTREAM = "upstream-secret"
PRIVATE_TEXT = "private lesson vorrei Živjo"
ADMIN = (impl.ADMIN_USERNAME, impl.ADMIN_PASSWORD)
ORIGIN = {"Origin": "http://testserver"}
AUTH = {"Authorization": f"Bearer {KEY}"}
MP3 = b"ID3" + bytes(32)
WAV = b"RIFF" + struct.pack("<I", 36) + b"WAVE" + bytes(32)


def good_provider():
    return {"name": "test-tts", "url": "https://speech.example.invalid/v1", "api_key": UPSTREAM,
            "models": [{"id": "tts-model", "voices": [{"id": "voice-a", "languages": ["sl", "it", "en"]}],
                        "formats": ["mp3", "wav"], "supports_speed": True}]}


def payload(**changes):
    out = {"model": "tts-model", "voice": "voice-a", "input": PRIVATE_TEXT}
    out.update(changes)
    return out


@pytest.fixture
def speech_client(tmp_path, monkeypatch):
    db_path = tmp_path / "app.db"
    config_path = tmp_path / "config.yml"
    config_path.write_text("providers:\n  - name: chat\n    models: [chat-model]\n    url: https://chat.example.invalid/v1\ngroups: {}\n")
    monkeypatch.setattr(impl, "DB_PATH", db_path)
    monkeypatch.setattr(impl, "CONFIG_PATH", config_path)
    impl.init_database()
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO API_Keys (name, key, created_at) VALUES (?, ?, ?)", ("pinme", KEY, "now"))
    with TestClient(impl.app) as client:
        calls = []
        def handler(request):
            calls.append(request)
            if json.loads(request.content).get("response_format") == "wav":
                return httpx.Response(200, headers={"Content-Type": "audio/wav"}, content=WAV)
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=MP3)
        fake = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(impl, "http_client", fake)
        # Don't modify the actual configured providers or credentials on disk.
        impl.config_data = impl.load_config()
        yield client, calls, db_path


def configure():
    impl.config_data[speech_config.KEY] = [good_provider()]


def test_requires_existing_proxy_key_and_empty_default(speech_client):
    client, calls, _ = speech_client
    for path in ("/v1/audio/speech/models", "/v1/audio/speech"):
        response = client.get(path) if path.endswith("models") else client.post(path, json=payload())
        assert response.status_code == 401
    assert client.get("/v1/audio/speech/models", headers=AUTH).json() == {"object": "list", "data": []}
    assert client.post("/v1/audio/speech", headers=AUTH, json=payload()).status_code == 404
    assert not calls


def test_discovery_only_configured_models_and_voices(speech_client):
    client, calls, _ = speech_client
    configure()
    res = client.get("/v1/audio/speech/models", headers=AUTH)
    assert res.status_code == 200 and res.headers["Cache-Control"] == "no-store"
    assert res.json()["data"] == [{"id": "tts-model", "object": "model", "voices": [{"id":"voice-a", "languages":["sl","it","en"]}], "formats":["mp3","wav"], "supports_speed":True}]
    assert UPSTREAM not in res.text and "speech.example" not in res.text
    assert not calls
    # The speech model never joins general chat model resolution/discovery.
    chat = client.get("/v1/models", headers=AUTH)
    assert chat.status_code == 200
    assert "tts-model" not in chat.text


def test_success_upstream_headers_exact_payload_and_private_logs(speech_client):
    client, calls, db_path = speech_client
    configure()
    form = payload(response_format="wav", speed=0.85)
    res = client.post("/v1/audio/speech", headers=AUTH, json=form)
    assert res.status_code == 200 and res.content == WAV
    assert res.headers["Content-Type"] == "audio/wav"
    assert res.headers["Cache-Control"] == "no-store" and res.headers["X-Request-ID"]
    assert len(calls) == 1 and str(calls[0].url) == "https://speech.example.invalid/v1/audio/speech"
    assert calls[0].headers["Authorization"] == "Bearer " + UPSTREAM
    assert json.loads(calls[0].content) == form
    assert KEY not in str(calls[0].headers)
    with sqlite3.connect(db_path) as db:
        row = db.execute("SELECT api_key,api_key_name,prompt,output,error,status_code,total_ms FROM Logs").fetchone()
    assert row[:6] == (None, "pinme", "[speech synthesis]", "", None, 200)
    assert row[6] >= 0


@pytest.mark.parametrize("changes,code", [
    ({"voice":"unknown"},400), ({"model":"unknown"},404), ({"input":""},400),
    ({"input":"x"*4097},413), ({"response_format":"json"},400), ({"speed": 9},400),
    ({"speed": True},400), ({"voice": []},400), ({"input": {"text":"secret"}},400),
    ({"extra":PRIVATE_TEXT},400), ({"response_format":[]},400),
])
def test_rejected_payload_never_sent_or_echoed(speech_client, changes, code):
    client, calls, _ = speech_client
    configure()
    res = client.post("/v1/audio/speech", headers=AUTH, json=payload(**changes))
    assert res.status_code == code
    assert PRIVATE_TEXT not in res.text and not calls


def test_missing_env_key_discovery_empty_and_no_requests(speech_client, monkeypatch):
    client, calls, _ = speech_client
    configure()
    provider = impl.config_data[speech_config.KEY][0]
    provider.pop("api_key")
    provider["api_key_env"] = "TEST_UNSET_SPEECH_KEY"
    monkeypatch.delenv("TEST_UNSET_SPEECH_KEY", raising=False)
    assert client.get("/v1/audio/speech/models", headers=AUTH).json()["data"] == []
    assert client.post("/v1/audio/speech", headers=AUTH, json=payload()).status_code == 503
    assert not calls
    monkeypatch.setenv("TEST_UNSET_SPEECH_KEY", "env-token")
    assert client.post("/v1/audio/speech", headers=AUTH, json=payload()).status_code == 200
    assert calls[0].headers["Authorization"] == "Bearer env-token"


def test_unsupported_speed_and_format_no_requests(speech_client):
    client, calls, _ = speech_client
    configure()
    model = impl.config_data[speech_config.KEY][0]["models"][0]
    model.update(supports_speed=False, formats=["mp3"])
    assert client.post("/v1/audio/speech", headers=AUTH, json=payload(speed=0.8)).status_code == 400
    assert client.post("/v1/audio/speech", headers=AUTH, json=payload(response_format="wav")).status_code == 400
    assert not calls
    assert client.post("/v1/audio/speech", headers=AUTH, json=payload(speed=1)).status_code == 200
    assert "speed" not in json.loads(calls[0].content)


@pytest.mark.parametrize("provider_status,provider_type,content,expected", [
    (429,"application/json",PRIVATE_TEXT.encode(),429),
    (302,"text/html",PRIVATE_TEXT.encode(),502),
    (401,"application/json",UPSTREAM.encode(),502),
    (200,"application/json",PRIVATE_TEXT.encode(),502),
    (200,"audio/mpeg",PRIVATE_TEXT.encode(),502),
])
def test_upstream_errors_are_sanitized_and_never_retried(speech_client, monkeypatch, provider_status,provider_type,content,expected):
    client, calls, db_path = speech_client
    configure()
    def handler(req):
        calls.append(req)
        return httpx.Response(provider_status, headers={"Content-Type":provider_type,"Location":"https://redirect.invalid"}, content=content)
    monkeypatch.setattr(impl,"http_client",httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    res = client.post("/v1/audio/speech", headers=AUTH,json=payload())
    assert res.status_code == expected and len(calls) == 1
    assert PRIVATE_TEXT not in res.text and UPSTREAM not in res.text
    with sqlite3.connect(db_path) as db:
        logs = str(db.execute("SELECT api_key,prompt,output,error FROM Logs").fetchall())
    assert PRIVATE_TEXT not in logs and UPSTREAM not in logs and KEY not in logs


def test_response_limit(speech_client, monkeypatch):
    client, calls, _ = speech_client
    configure()
    monkeypatch.setattr(audio_speech,"MAX_OUTPUT_BYTES",4)
    res = client.post("/v1/audio/speech",headers=AUTH,json=payload())
    assert res.status_code == 502 and len(calls) == 1


def test_admin_form_is_opt_in_authenticated_same_origin_and_no_probe(speech_client):
    client, calls, _ = speech_client
    form = {"name":"test-tts","base_url":"https://speech.example.invalid/v1","model":"tts-model",
            "voices":"voice-a: sl,it,en","api_key":UPSTREAM,"formats":"mp3,wav","supports_speed":"true"}
    route = "/admin/providers/audio-speech"
    assert client.post(route,data=form).status_code == 401
    assert client.post(route,data=form,auth=ADMIN).status_code == 403
    html = client.get("/admin/providers",auth=ADMIN)
    assert html.status_code == 200 and f'action="{route}"' in html.text
    assert client.post(route,data=form,auth=ADMIN,headers=ORIGIN,follow_redirects=False).status_code == 303
    assert client.post(route,data=form,auth=ADMIN,headers=ORIGIN,follow_redirects=False).status_code == 400
    assert UPSTREAM not in client.get("/admin/providers",auth=ADMIN).text
    assert not calls
    assert [p["name"] for p in impl.config_data["providers"]] == ["chat"]
    assert client.get("/v1/audio/speech/models",headers=AUTH).json()["data"][0]["id"] == "tts-model"
    assert client.post(route+"/remove",data={"name":"test-tts"},auth=ADMIN,headers=ORIGIN,follow_redirects=False).status_code == 303
    assert client.get("/v1/audio/speech/models",headers=AUTH).json()["data"] == []


@pytest.mark.parametrize("url", ["file:///etc/passwd", "https://user:pass@example.com/v1", "https://example.com/v1?x=y", "https://example.com/v1/audio/transcriptions", "https://example.com/v1#foo"])
def test_reject_unsafe_or_wrong_urls(url):
    with pytest.raises(ValueError):
        speech_config.speech_url(url)


def test_full_entrypoint_registers_speech_routes():
    import subprocess
    script = """import full_entrypoint
routes = {(r.path, method) for r in full_entrypoint.app.routes if hasattr(r, 'methods') for method in r.methods}
assert ('/v1/audio/speech', 'POST') in routes
assert ('/v1/audio/speech/models', 'GET') in routes
"""
    subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1], check=True)


def azure_form(**updates):
    values = {"name":"azure-speech", "region":"westeurope", "api_key":UPSTREAM,
              "free_tier_confirmed":"true"}
    values.update(updates)
    return values


def azure_payload(**updates):
    values = {"model":speech_config.AZURE_MODEL, "voice":"sl-SI-PetraNeural", "input":PRIVATE_TEXT}
    values.update(updates)
    return values


def test_azure_admin_and_ssml_exact_request(speech_client, monkeypatch):
    import xml.etree.ElementTree as ET
    client, calls, db_path = speech_client
    route = "/admin/providers/audio-speech/azure"
    assert client.post(route,data=azure_form()).status_code == 401
    assert client.post(route,data=azure_form(),auth=ADMIN).status_code == 403
    assert client.post(route,data=azure_form(free_tier_confirmed="false"),auth=ADMIN,headers=ORIGIN).status_code == 400
    assert client.post(route,data=azure_form(),auth=ADMIN,headers=ORIGIN,follow_redirects=False).status_code == 303
    html = client.get("/admin/providers",auth=ADMIN).text
    assert "Add Azure Speech" in html and UPSTREAM not in html
    assert not calls
    models = client.get("/v1/audio/speech/models",headers=AUTH).json()["data"]
    assert models[0]["id"] == "azure-standard-neural"
    assert {v["languages"][0] for v in models[0]["voices"]} == {"sl","it","en"}
    text = 'Živjo & <break time="5s"/> \'ciao\' "it"'
    def handler(req):
        calls.append(req)
        return httpx.Response(200,headers={"Content-Type":"audio/mpeg"},content=MP3)
    monkeypatch.setattr(impl,"http_client",httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    response = client.post("/v1/audio/speech",headers=AUTH,json=azure_payload(input=text,speed=.85))
    assert response.status_code == 200 and response.content == MP3 and len(calls) == 1
    request = calls[0]
    assert str(request.url) == "https://westeurope.tts.speech.microsoft.com/cognitiveservices/v1"
    assert request.headers["ocp-apim-subscription-key"] == UPSTREAM
    assert "authorization" not in request.headers and KEY not in str(request.headers)
    assert request.headers["content-type"] == "application/ssml+xml"
    assert request.headers["x-microsoft-outputformat"] == "audio-24khz-96kbitrate-mono-mp3"
    root = ET.fromstring(request.content)
    ns = {"s":"http://www.w3.org/2001/10/synthesis"}
    voice = root.find("s:voice",ns)
    assert voice.attrib["name"] == "sl-SI-PetraNeural"
    assert root.attrib["{http://www.w3.org/XML/1998/namespace}lang"] == "sl-SI"
    prosody = voice.find("s:prosody",ns)
    assert prosody.attrib["rate"] == "-15.00%" and prosody.text == text and len(prosody) == 0
    with sqlite3.connect(db_path) as db:
        logs = str(db.execute("SELECT api_key,prompt,output,error FROM Logs").fetchall())
    assert text not in logs and UPSTREAM not in logs and KEY not in logs


@pytest.mark.parametrize("changes", [
    {"region":"evil.com"}, {"region":"westeurope/path"}, {"resource":"my-resource.evil.com"},
    {"resource":"name@invalid"}, {"api_key":"","api_key_env":""},
])
def test_azure_invalid_configuration_is_not_saved(speech_client, changes):
    client,calls,_ = speech_client
    response = client.post("/admin/providers/audio-speech/azure",data=azure_form(**changes),
                           auth=ADMIN,headers=ORIGIN,follow_redirects=False)
    assert response.status_code == 400 and not calls
    assert UPSTREAM not in response.text
    assert client.get("/v1/audio/speech/models",headers=AUTH).json()["data"] == []


@pytest.mark.parametrize("changes", [
    {"input":"bad\x00text"}, {"speed":.3}, {"speed":3}, {"voice":"unapproved:DragonHDLatestNeural"},
    {"response_format":"wav"},
])
def test_azure_invalid_requests_do_not_call_provider(speech_client, changes):
    client,calls,_ = speech_client
    impl.config_data[speech_config.KEY] = [speech_config.azure_provider("azure","westeurope","",UPSTREAM,"")]
    assert client.post("/v1/audio/speech",headers=AUTH,json=azure_payload(**changes)).status_code == 400
    assert not calls


def test_azure_custom_resource_endpoint_and_locale():
    p = speech_config.azure_provider("azure","westeurope","test-speech",UPSTREAM,"")
    speech_config.validate_config({speech_config.KEY:[p]})
    for voice, locale in (("it-IT-IrmaNeural","it-IT"),("en-US-JennyNeural","en-US")):
        url,headers,kwargs = audio_speech.azure_request(p,azure_payload(voice=voice),"mp3",UPSTREAM)
        assert url == "https://test-speech.cognitiveservices.azure.com/tts/cognitiveservices/v1"
        assert ('xml:lang="'+locale+'"').encode() in kwargs["content"]
        assert headers["Ocp-Apim-Subscription-Key"] == UPSTREAM


def google_secret(**updates):
    info = {"type":"service_account", "project_id":"ai-proxy", "client_email":"pinme@ai-proxy.iam.gserviceaccount.com",
            "token_uri":"https://oauth2.googleapis.com/token", "private_key":"-----BEGIN PRIVATE KEY-----\nPRIVATE_TEST_TOKEN\n-----END PRIVATE KEY-----"}
    info.update(updates)
    return json.dumps(info)


def google_payload(**updates):
    values = {"model":"google-chirp3-hd","voice":"sl-SI-Chirp3-HD-Achernar","input":"Živjo, ciao!"}
    values.update(updates)
    return values


def configure_google():
    impl.config_data[speech_config.KEY] = [speech_config.google_provider("google-tts","ai-proxy",google_secret(),"")]


def test_google_admin_and_native_rest_and_budget(speech_client, monkeypatch):
    import base64
    import google_speech as gs
    client,calls,db_path = speech_client
    route = "/admin/providers/audio-speech/google"
    form = {"name":"google-tts","project":"ai-proxy","service_account_json":google_secret(),"free_limit_confirmed":"true"}
    assert client.post(route,data=form).status_code == 401
    assert client.post(route,data=form,auth=ADMIN).status_code == 403
    assert client.post(route,data={**form,"free_limit_confirmed":"false"},auth=ADMIN,headers=ORIGIN).status_code == 400
    assert client.post(route,data=form,auth=ADMIN,headers=ORIGIN,follow_redirects=False).status_code == 303
    html = client.get("/admin/providers",auth=ADMIN).text
    assert "Add Google Chirp 3 HD" in html and "PRIVATE_TEST_TOKEN" not in html and not calls
    models = client.get("/v1/audio/speech/models",headers=AUTH).json()["data"]
    assert models[0]["id"] == "google-chirp3-hd" and {v["languages"][0] for v in models[0]["voices"]} == {"sl","it","en"}
    async def token(*args):
        return "TEMP_TEST_TOKEN"
    monkeypatch.setattr(gs,"access_token",token)
    def handler(req):
        calls.append(req)
        return httpx.Response(200,headers={"Content-Type":"application/json"},
                              json={"audioContent":base64.b64encode(MP3).decode()})
    monkeypatch.setattr(impl,"http_client",httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    form = google_payload(speed=.85)
    response = client.post("/v1/audio/speech",headers=AUTH,json=form)
    assert response.status_code == 200 and response.content == MP3 and len(calls) == 1
    req = calls[0]
    assert str(req.url) == gs.URL and req.headers["authorization"] == "Bearer TEMP_TEST_TOKEN"
    assert req.headers["x-goog-user-project"] == "ai-proxy" and KEY not in str(req.headers)
    assert json.loads(req.content) == {"input":{"text":form["input"]},"voice":{"languageCode":"sl-SI","name":form["voice"]},
                                      "audioConfig":{"audioEncoding":"MP3","speakingRate":.85}}
    assert gs.usage(db_path) == len(form["input"].encode("utf-8"))
    with sqlite3.connect(db_path) as db:
        assert "Živjo" not in str(db.execute("SELECT prompt,output,error FROM Logs").fetchall())
    monkeypatch.setattr(gs,"MONTH_LIMIT",gs.usage(db_path))
    response = client.post("/v1/audio/speech",headers=AUTH,json=form)
    assert response.status_code == 429 and len(calls) == 1


@pytest.mark.parametrize("changes",[{"token_uri":"https://evil.invalid"}, {"project_id":"other-project"},
                                    {"client_email":"someone@other-project.iam.gserviceaccount.com"},
                                    {"universe_domain":"evil.invalid"}, {"type":"authorized_user"}])
def test_google_rejects_wrong_credential_metadata(speech_client, changes):
    client,calls,_ = speech_client
    response = client.post("/admin/providers/audio-speech/google",data={"project":"ai-proxy","service_account_json":google_secret(**changes),
                    "free_limit_confirmed":"true"},auth=ADMIN,headers=ORIGIN)
    assert response.status_code == 400 and "PRIVATE_TEST_TOKEN" not in response.text and not calls


def test_google_failed_calls_reserved_and_never_retried(speech_client, monkeypatch):
    import google_speech as gs
    client,calls,db_path = speech_client
    configure_google()
    async def token(*args):
        return "TEMP_TEST_TOKEN"
    monkeypatch.setattr(gs,"access_token",token)
    def handler(req):
        calls.append(req)
        return httpx.Response(429,json={"error":"SECRET_ERROR"})
    monkeypatch.setattr(impl,"http_client",httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    form = google_payload()
    response = client.post("/v1/audio/speech",headers=AUTH,json=form)
    assert response.status_code == 429 and "SECRET_ERROR" not in response.text and len(calls) == 1
    assert gs.usage(db_path) == len(form["input"].encode())
    assert client.post("/v1/audio/speech",headers=AUTH,json=google_payload(response_format="wav")).status_code == 400
    assert client.post("/v1/audio/speech",headers=AUTH,json=google_payload(input="ž"*2501)).status_code == 413
    assert len(calls) == 1


def test_google_atomic_rolling_cap_and_missing_db(tmp_path, monkeypatch):
    import concurrent.futures
    from fastapi import HTTPException
    import google_speech as gs
    p = tmp_path / "ledger.db"
    gs.init_ledger(p); monkeypatch.setattr(gs,"MONTH_LIMIT",100)
    ts = 2_000_000_000
    def run(i):
        try:
            gs.reserve(p,"ai-proxy" if i%2 else "new-project","renamed-"+str(i),10,now=ts)
            return True
        except HTTPException as e:
            assert e.status_code == 429
            return False
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(run,range(40))) == 10
    with pytest.raises(HTTPException) as exc:
        gs.reserve(p,"new-project","renamed",1,now=ts+31*86400)
    assert exc.value.status_code == 429
    gs.reserve(p,"new-project","renamed",1,now=ts+32*86400)
    p.unlink()
    with pytest.raises(HTTPException) as exc:
        gs.reserve(p,"ai-proxy","renamed",1)
    assert exc.value.status_code == 503 and not p.exists()


@pytest.mark.asyncio
async def test_google_token_exchange_is_bounded_and_cached(monkeypatch):
    import google_speech as gs
    gs.TOKEN_CACHE.clear()
    monkeypatch.setattr(gs,"_jwt_assertion",lambda p:"signed-test-assertion")
    calls=[]
    def handler(req):
        calls.append(req)
        return httpx.Response(200,json={"access_token":"TEMP_TEST_TOKEN","expires_in":3600})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        info=speech_config.google_service_account(google_secret(),"ai-proxy")
        assert await gs.access_token(client,info) == "TEMP_TEST_TOKEN"
        assert await gs.access_token(client,info) == "TEMP_TEST_TOKEN"
    assert len(calls)==1 and str(calls[0].url)=="https://oauth2.googleapis.com/token"
    assert b"signed-test-assertion" in calls[0].content and b"PRIVATE_TEST_TOKEN" not in calls[0].content
    gs.TOKEN_CACHE.clear()


def test_google_oauth_assertion_real_offline_signing():
    jwt = pytest.importorskip("google.auth.jwt")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    from cryptography.hazmat.primitives.asymmetric import rsa
    import google_speech as gs
    key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
    info = speech_config.google_service_account(google_secret(private_key=pem),"ai-proxy")
    assertion = gs._jwt_assertion(info)
    payload = jwt.decode(assertion,verify=False)
    assert payload["iss"] == info["client_email"]
    assert payload["aud"] == "https://oauth2.googleapis.com/token"
    assert payload["scope"] == gs.SCOPE
    assert payload["exp"] - payload["iat"] == 3600


def test_playground_audio_entrypoints_reuse_proxy_and_hide_credentials(speech_client, monkeypatch):
    import playground_audio
    client,calls,db_path = speech_client
    configure()
    impl.config_data["providers"].append({"name":"stt","api_mode":"openai_audio_transcriptions","url":"https://stt.example.invalid/v1","api_key":"stt-private","models":["whisper-fixture"]})
    route="/admin/playground/audio"
    assert client.get(route+"/models").status_code == 401
    result=client.get(route+"/models",auth=ADMIN)
    assert result.status_code==200 and result.json()["stt"]==["whisper-fixture"]
    assert result.json()["tts"][0]["id"]=="tts-model" and UPSTREAM not in result.text and "stt-private" not in result.text
    page=client.get("/admin/playground",auth=ADMIN)
    assert page.status_code==200 and all(x in page.text for x in ("Text to speech","Speech to text","New chat","Record microphone"))
    assert 'value="provider:stt"' not in page.text and UPSTREAM not in page.text
    assert client.post(route+"/speech",json=payload(),auth=ADMIN).status_code==403
    assert client.post(route+"/speech",json=payload(),headers=ORIGIN).status_code==401
    assert not calls
    response=client.post(route+"/speech",json=payload(),headers=ORIGIN,auth=ADMIN)
    assert response.status_code==200 and response.content==MP3 and int(response.headers["X-Elapsed-MS"])>=0
    def handler(req):
        calls.append(req)
        return httpx.Response(200,json={"text":"test transcript"})
    monkeypatch.setattr(impl,"http_client",httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    response=client.post(route+"/transcriptions",data={"model":"whisper-fixture","language":"it"},
                         files={"file":("fixture.wav",WAV,"audio/wav")},headers=ORIGIN,auth=ADMIN)
    assert response.status_code==200 and response.json()["text"]=="test transcript" and response.json()["elapsed_ms"]>=0
    assert str(calls[-1].url)=="https://stt.example.invalid/v1/audio/transcriptions"
    with sqlite3.connect(db_path) as db:
        logs=str(db.execute("SELECT api_key,api_key_name,prompt,output,error FROM Logs").fetchall())
    assert "test transcript" not in logs and "fixture.wav" not in logs and UPSTREAM not in logs
    before=len(calls)
    assert client.post(route+"/transcriptions",data={"model":"chat-model"},files={"file":("x.wav",WAV,"audio/wav")},headers=ORIGIN,auth=ADMIN).status_code==400
    assert len(calls)==before


def test_playground_google_cap_not_bypassed(speech_client,monkeypatch):
    import playground_audio
    import google_speech as gs
    client,calls,db_path=speech_client
    configure_google()
    async def token(*args):return "TEMP_TEST_TOKEN"
    monkeypatch.setattr(gs,"access_token",token)
    monkeypatch.setattr(gs,"MONTH_LIMIT",1)
    response=client.post("/admin/playground/audio/speech",json=google_payload(),headers=ORIGIN,auth=ADMIN)
    assert response.status_code == 429 and not calls


def test_playground_multi_turn_context_passes_exact_wire_messages(speech_client,monkeypatch):
    client,calls,_=speech_client
    context=[{"role":"user","content":"My name is Luka"},{"role":"assistant","content":"Hello, Luka!"}]
    async def fake_provider(name,model,prompt,image_data_url="",history=None):
        assert history==context
        return {"success":True,"provider":name,"status_code":200,"assistant_text":"Luka","response":"Luka"}
    monkeypatch.setattr(impl,"test_provider_model",fake_provider)
    data={"provider":"provider:chat","model":"chat-model","prompt":"What's my name?","history":json.dumps(context)}
    response=client.post("/admin/playground/run",auth=ADMIN,data=data)
    assert response.status_code==200,response.text
    assert "My name is Luka" in response.json()["curl_command"]
    done=client.get("/admin/playground/jobs/"+response.json()["job_id"],auth=ADMIN).json()
    assert done["success"] and done["assistant_text"]=="Luka"
    invalid=[{"role":"system","content":"bad"}]
    assert client.post("/admin/playground/run",auth=ADMIN,data={**data,"history":json.dumps(invalid)}).status_code==400
