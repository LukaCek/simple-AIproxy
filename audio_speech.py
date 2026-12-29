"""Authenticated OpenAI-compatible speech output, without chat-provider probes."""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import time
import uuid
from xml.sax.saxutils import escape, quoteattr
from datetime import datetime
from urllib.parse import urlencode

import httpx
import error_policy
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

import main_impl as _impl
import speech_config as config
import google_speech
from audio_transcriptions import _verify_admin_form

MAX_INPUT_CHARS = 4096
MAX_REQUEST_BYTES = 64 * 1024
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
AUDIO_TIMEOUT_SECONDS = float(os.getenv("AIPROXY_SPEECH_TIMEOUT_SECONDS", "60"))
MIME_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav"}


def _speech_snapshot():
    with _impl.config_lock:
        return copy.deepcopy({config.KEY: _impl.config_data.get(config.KEY, [])})


@_impl.app.get("/v1/audio/speech/models")
async def speech_models(api_key_record=Depends(_impl.validate_api_key)):
    del api_key_record
    try:
        models = config.capabilities(_speech_snapshot())
    except ValueError:
        raise HTTPException(503, "Speech provider configuration is invalid") from None
    return JSONResponse({"object": "list", "data": models}, headers={"Cache-Control": "no-store"})


def public_providers():
    try:
        snapshot = _speech_snapshot()
        config.validate_config(snapshot)
    except ValueError:
        return []
    return [{"name": p["name"], "models": [m["id"] for m in p["models"]],
             "ready": config.ready(p), "kind": p.get("kind", "openai"), "usage": google_speech.usage(_impl.DB_PATH) if p.get("kind") == "google" else None} for p in snapshot.get(config.KEY, [])]


def parse_voices(value):
    voices = []
    for line in value.splitlines():
        if not line.strip():
            continue
        voice, sep, languages = line.partition(":")
        if not sep:
            raise ValueError("Use one voice per line: voice-id: sl,it,en")
        voices.append({"id": voice.strip(), "languages": [lang.strip().lower() for lang in languages.split(",")]})
    return voices


@_impl.app.post("/admin/providers/audio-speech", dependencies=[Depends(_impl.verify_admin), Depends(_verify_admin_form)])
async def add_speech_provider(
    name: str = Form(...), base_url: str = Form(...), model: str = Form(...),
    voices: str = Form(...), formats: str = Form("mp3"), api_key: str = Form(""),
    api_key_env: str = Form(""), no_auth: bool = Form(False), supports_speed: bool = Form(False),
    description: str = Form(""),
):
    try:
        provider = dict(name=name.strip(), url=config.speech_url(base_url.strip()), api_key=api_key.strip(),
                        api_key_env=api_key_env.strip(), no_auth=no_auth, description=description.strip(),
                        models=[dict(id=model.strip(), voices=parse_voices(voices),
                                     formats=[fmt.strip().lower() for fmt in formats.split(",")],
                                     supports_speed=supports_speed)])
        with _impl.config_lock:
            updated = copy.deepcopy(_impl.config_data)
            updated.setdefault(config.KEY, []).append(provider)
            config.validate_config(updated)
            _impl.save_config(updated)
    except (ValueError, AttributeError) as exc:
        # Do not echo configuration data (especially credentials) to clients.
        raise HTTPException(400, str(exc) if isinstance(exc, ValueError) else "Invalid speech provider configuration") from None
    return RedirectResponse("/admin/providers?" + urlencode({"message": "Speech provider saved; no synthesis request sent."}), 303)


@_impl.app.post("/admin/providers/audio-speech/azure", dependencies=[Depends(_impl.verify_admin), Depends(_verify_admin_form)])
async def add_azure_speech_provider(
    name: str = Form("azure-speech"), region: str = Form(...),
    resource: str = Form(""), api_key: str = Form(""), api_key_env: str = Form(""),
    free_tier_confirmed: bool = Form(False),
):
    if not free_tier_confirmed:
        raise HTTPException(400, "Confirm that your Azure Speech resource uses the Free F0 pricing tier")
    provider = config.azure_provider(name.strip(), region.strip().lower(), resource.strip().lower(),
                                     api_key.strip(), api_key_env.strip())
    try:
        with _impl.config_lock:
            updated = copy.deepcopy(_impl.config_data)
            updated.setdefault(config.KEY, []).append(provider)
            config.validate_config(updated)
            _impl.save_config(updated)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/admin/providers?" + urlencode({"message": "Azure Speech saved; no synthesis request sent."}), 303)


@_impl.app.post("/admin/providers/audio-speech/google", dependencies=[Depends(_impl.verify_admin), Depends(_verify_admin_form)])
async def add_google_speech_provider(
    name: str = Form("google-chirp3"), project: str = Form(...),
    service_account_json: str = Form(""), service_account_env: str = Form(""),
    free_limit_confirmed: bool = Form(False),
):
    if not free_limit_confirmed:
        raise HTTPException(400, "Confirm the Google Cloud free-usage conditions")
    provider = config.google_provider(name.strip(), project.strip(), service_account_json.strip(), service_account_env.strip())
    try:
        with _impl.config_lock:
            updated = copy.deepcopy(_impl.config_data)
            updated.setdefault(config.KEY, []).append(provider)
            config.validate_config(updated)
            _impl.save_config(updated)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/admin/providers?" + urlencode({"message": "Google Chirp 3 HD saved; no synthesis request sent."}), 303)


@_impl.app.post("/admin/providers/audio-speech/remove", dependencies=[Depends(_impl.verify_admin), Depends(_verify_admin_form)])
async def delete_speech_provider(name: str = Form(...)):
    with _impl.config_lock:
        updated = copy.deepcopy(_impl.config_data)
        entries = updated.get(config.KEY, [])
        if not isinstance(entries, list):
            raise HTTPException(400, "Repair invalid speech provider configuration first")
        remaining = [item for item in entries if not isinstance(item, dict) or item.get("name") != name]
        if len(remaining) == len(entries):
            raise HTTPException(404, "Speech provider not found")
        updated[config.KEY] = remaining
        _impl.save_config(updated)
    return RedirectResponse("/admin/providers?" + urlencode({"message": "Speech provider removed."}), 303)


async def read_payload(request):
    # Manual bounded parsing avoids FastAPI validation echoing private text.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "Speech request exceeds proxy size limit")
        raw.extend(chunk)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "Invalid speech request JSON") from None
    if not isinstance(data, dict) or set(data) - {"model", "voice", "input", "response_format", "speed"}:
        raise HTTPException(400, "Expected model, voice, input, optional response_format and speed")
    if not config.valid_id(data.get("model")) or not config.valid_id(data.get("voice")):
        raise HTTPException(400, "Speech model and voice are required")
    speech = data.get("input")
    if not isinstance(speech, str) or not speech.strip():
        raise HTTPException(400, "Speech input must be nonempty text")
    try:
        speech.encode("utf-8")
    except UnicodeError:
        raise HTTPException(400, "Speech input must be valid Unicode text") from None
    if len(speech) > MAX_INPUT_CHARS:
        raise HTTPException(413, "Speech input exceeds character limit")
    fmt = data.get("response_format", "mp3")
    if not isinstance(fmt, str) or fmt not in MIME_TYPES:
        raise HTTPException(400, "Speech response_format must be mp3 or wav")
    speed = data.get("speed", 1)
    if type(speed) not in (int, float) or not 0.25 <= speed <= 4 or not math.isfinite(speed):
        raise HTTPException(400, "Speech speed must be from 0.25 to 4")
    return data, fmt


def resolve_model(data, fmt):
    snapshot = _speech_snapshot()
    try:
        config.validate_config(snapshot)
    except ValueError:
        raise HTTPException(503, "Speech provider configuration is invalid") from None
    for provider in snapshot.get(config.KEY, []):
        for model in provider["models"]:
            if model["id"] != data["model"]:
                continue
            if not config.ready(provider):
                raise HTTPException(503, "Speech provider has no configured credential")
            if data["voice"] not in {v["id"] for v in model["voices"]}:
                raise HTTPException(400, "Voice is not configured for this speech model")
            if fmt not in model.get("formats", ["mp3"]):
                raise HTTPException(400, "Requested speech format is not configured for this model")
            if data.get("speed", 1) != 1 and not model.get("supports_speed", False):
                raise HTTPException(400, "Speed is not configured for this speech model")
            return provider, model
    raise HTTPException(404, "Speech model not configured")


def valid_audio(body, fmt):
    if fmt == "wav":
        return len(body) >= 44 and body[:4] == b"RIFF" and body[8:12] == b"WAVE"
    return len(body) >= 4 and (body[:3] == b"ID3" or (body[0] == 255 and body[1] & 224 == 224))


def safe_log(record, provider, model, status, request_id, started, t0, first_response, error=None):
    try:
        end = datetime.utcnow().isoformat()
        first_at, first_ms = first_response or (None, None)
        # Never persist raw speech text, audio, upstream error body, or credentials.
        _impl.insert_log(None, record["name"], model, model, provider, model, status,
                         started, first_at, end, first_ms, (time.monotonic() - t0) * 1000,
                         "[speech synthesis]", None, error, request_id=request_id, request_type="tts")
    except Exception:
        pass


def azure_request(provider, data, fmt, token):
    # XML 1.0 disallows control characters even when escaped. Never accept user
    # markup or interpolate its contents into attributes.
    speech = data["input"]
    if any(not (c in "\t\n\r" or 0x20 <= ord(c) <= 0xD7FF or
                0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF) for c in speech):
        raise HTTPException(400, "Speech text contains unsupported XML characters")
    voice = data["voice"]
    locale = voice[:5]
    speed = data.get("speed", 1)
    # Azure prosody's documented 0.5x–2x range. Do not silently clamp.
    if not 0.5 <= speed <= 2:
        raise HTTPException(400, "Azure Speech speed must be from 0.5 to 2")
    rate = quoteattr(f"{(speed - 1) * 100:+.2f}%")
    ssml = ('<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang='
            + quoteattr(locale) + '><voice name=' + quoteattr(voice) + '><prosody rate='
            + rate + '>' + escape(speech) + '</prosody></voice></speak>')
    return (config.azure_url(provider["region"], provider.get("resource", "")),
            {"Ocp-Apim-Subscription-Key": token, "Content-Type": "application/ssml+xml",
             "X-Microsoft-OutputFormat": "audio-24khz-96kbitrate-mono-mp3",
             "Accept": MIME_TYPES[fmt], "User-Agent": "aiproxy/1.0"},
            {"content": ssml.encode("utf-8")})


@_impl.app.post("/v1/audio/speech")
async def synthesize(request: Request, api_key_record=Depends(_impl.validate_api_key)):
    data, fmt = await read_payload(request)
    provider, model = resolve_model(data, fmt)
    payload = {"model": model["id"], "voice": data["voice"], "input": data["input"], "response_format": fmt}
    if model.get("supports_speed", False) and "speed" in data:
        payload["speed"] = data["speed"]
    headers = {"Accept": MIME_TYPES[fmt], "User-Agent": "aiproxy/1.0"}
    token = config.credential(provider)
    is_google = provider.get("kind") == "google"
    if is_google:
        units, google_payload = google_speech.request_payload(data)
        url, request_data = google_speech.URL, {"json": google_payload}
    elif provider.get("kind") == "azure":
        url, headers, request_data = azure_request(provider, data, fmt, token)
    else:
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = config.speech_url(provider["url"])
        request_data = {"json": payload}
    started, t0 = datetime.utcnow().isoformat(), time.monotonic()
    request_id = str(uuid.uuid4())
    first_response = None
    status, error = 502, "Speech provider failed"
    body = bytearray()
    diagnosis = None
    try:
        if _impl.http_client is None:
            raise HTTPException(503, "Speech client unavailable")
        if is_google:
            info = config.google_service_account(token, provider["project"])
            auth_token = await google_speech.access_token(_impl.http_client, info)
            headers = {"Authorization": f"Bearer {auth_token}", "x-goog-user-project": provider["project"],
                       "Content-Type": "application/json", "Accept": "application/json"}
            await asyncio.to_thread(google_speech.reserve, _impl.DB_PATH, provider["project"], provider["name"], units)
        # Never auto-retry a synthesis request: it can be billable even if a
        # response is lost. No redirects (credentials remain on configured host).
        async with asyncio.timeout(AUDIO_TIMEOUT_SECONDS), _impl.http_client.stream("POST", url, **request_data,
                                           headers=headers, timeout=AUDIO_TIMEOUT_SECONDS,
                                           follow_redirects=False) as upstream:
            if not 200 <= upstream.status_code < 300:
                code = upstream.status_code
                status = code if code in {400, 413, 422, 429} else 502
                diagnosis = error_policy.status_diagnostic(code, "") or error_policy.Diagnostic("provider_unavailable")
                error = f"Speech provider returned HTTP {code}"
                raise HTTPException(status, error)
            media_type = upstream.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            allowed = {MIME_TYPES[fmt], "application/octet-stream", "audio/x-wav" if fmt == "wav" else "audio/mp3"}
            if is_google:
                allowed = {"application/json"}
            if media_type not in allowed:
                diagnosis = error_policy.Diagnostic("invalid_provider_response")
                raise HTTPException(502, "Speech provider returned unexpected content type")
            async for chunk in upstream.aiter_bytes():
                if chunk and first_response is None:
                    first_response = (datetime.utcnow().isoformat(), (time.monotonic() - t0) * 1000)
                limit = ((MAX_OUTPUT_BYTES + 2) // 3) * 4 + 4096 if is_google else MAX_OUTPUT_BYTES
                if len(body) + len(chunk) > limit:
                    diagnosis = error_policy.Diagnostic("invalid_provider_response")
                    raise HTTPException(502, "Speech provider output exceeds proxy limit")
                body.extend(chunk)
            if is_google:
                body = google_speech.decode_response(body, MAX_OUTPUT_BYTES)
            if not valid_audio(body, fmt):
                diagnosis = error_policy.Diagnostic("invalid_provider_response")
                raise HTTPException(502, "Speech provider returned invalid audio")
        status, error = 200, None
        return Response(bytes(body), media_type=MIME_TYPES[fmt], headers={"Cache-Control": "no-store", "X-Request-ID": request_id})
    except (TimeoutError, httpx.TimeoutException) as exc:
        diagnosis = error_policy.transport(exc)
        status, error = 504, "Speech provider timed out"
        raise HTTPException(status, error) from None
    except httpx.HTTPError as exc:
        diagnosis = error_policy.transport(exc)
        status, error = 502, "Speech provider connection failed"
        raise HTTPException(status, error) from None
    except HTTPException as exc:
        status, error = exc.status_code, str(exc.detail)
        raise
    except Exception:
        diagnosis = error_policy.Diagnostic("execution_uncertain")
        status, error = 502, "Speech provider failed"
        raise HTTPException(status, error) from None
    finally:
        safe_log(api_key_record, provider["name"], model["id"], status, request_id, started, t0, first_response, diagnosis or error)
