"""OpenAI-compatible audio transcription proxy routes.

This extension keeps speech-to-text provider credentials on the AIProxy server
and exposes the standard ``POST /v1/audio/transcriptions`` endpoint to clients.
Providers opt in with ``api_mode: openai_audio_transcriptions``.
"""

from __future__ import annotations

import copy
import json
import os
import time
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlencode, urlparse, urlunparse

import httpx
import error_policy
import uuid
from fastapi import Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import RedirectResponse, Response

import main_impl as _impl

MAX_AUDIO_BYTES = int(os.getenv("AIPROXY_MAX_AUDIO_BYTES", str(25 * 1024 * 1024)))
AUDIO_TIMEOUT_SECONDS = float(os.getenv("AIPROXY_AUDIO_TIMEOUT_SECONDS", "120"))
FALLBACK_STATUSES = {401, 403, 408, 409, 425, 429, 500, 502, 503, 504}


def resolve_audio_transcription_url(endpoint: dict[str, Any]) -> str:
    raw_url = str(endpoint.get("url") or "").strip().rstrip("/")
    if not raw_url:
        raise HTTPException(status_code=400, detail="Transcription provider URL is missing")
    parsed = urlparse(raw_url)
    if not parsed.scheme or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Transcription provider URL is invalid")
    path = (parsed.path or "").rstrip("/")
    if not path.endswith("/audio/transcriptions"):
        if path.endswith("/v1"):
            path += "/audio/transcriptions"
        else:
            path += "/v1/audio/transcriptions"
    return urlunparse(parsed._replace(path=path))


def _live_provider(name: str) -> dict[str, Any] | None:
    for provider in _impl.config_data.get("providers", []):
        if isinstance(provider, dict) and str(provider.get("name") or "") == name:
            return provider
    return None


AUDIO_MODE = "openai_audio_transcriptions"


def transcription_groups():
    with _impl.config_lock:
        groups = copy.deepcopy(_impl.config_data.get("transcription_groups") or {})
        for group in groups.values():
            for member in group.get("members", []):
                provider = _live_provider(member["provider"])
                member["available"] = bool(
                    provider and provider.get("api_mode") == AUDIO_MODE
                    and member["model"] in provider.get("models", [])
                )
        return groups


def _group_members(values, config):
    providers = {
        provider["name"]: provider for provider in config.get("providers", [])
        if isinstance(provider, dict) and provider.get("name") and provider.get("api_mode") == AUDIO_MODE
    }
    members = []
    for value in values:
        if (not isinstance(value, dict) or set(value) != {"provider", "model"}
                or not all(isinstance(part, str) and part.strip() for part in value.values())):
            raise HTTPException(400, "Invalid transcription group member")
        name, model = value["provider"], value["model"]
        if model not in providers.get(name, {}).get("models", []):
            raise HTTPException(400, f"Transcription model '{model}' is not configured on '{name}'")
        member = {"provider": name, "model": model}
        if member not in members:
            members.append(member)
    if not members:
        raise HTTPException(400, "At least one transcription model is required")
    return members


def _form_members(values: list[str]) -> list[dict[str, str]]:
    members = []
    for value in values:
        try:
            pair = json.loads(value)
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Invalid transcription group member") from None
        members.append({"provider": pair[0], "model": pair[1]})
    return members


def _verify_admin_form(request: Request) -> None:
    origin = request.headers.get("origin", "")
    if not origin or urlparse(origin).netloc != request.url.netloc:
        raise HTTPException(403, "Same-origin admin form required")


def store_transcription_group(
    name: str, strategy: str, members: list[dict[str, str]], *, update: bool = False,
) -> str:
    name = name.strip()
    if not name or len(name) > 120 or any(not c.isprintable() for c in name):
        raise HTTPException(400, "Enter a group name of 1–120 printable characters")
    if strategy not in {"fallback", "round_robin"}:
        raise HTTPException(400, "Invalid transcription group strategy")
    with _impl.config_lock:
        config = copy.deepcopy(_impl.config_data)
        groups = config.setdefault("transcription_groups", {})
        if update != (name in groups):
            raise HTTPException(409, "Group already exists" if not update else "Group no longer exists")
        if not update and (
            name in config.get("groups", {}) or any(
                name in provider.get("models", []) for provider in config.get("providers", [])
                if isinstance(provider, dict)
            )
        ):
            raise HTTPException(409, "Name is already used by a model or chat group")
        groups[name] = {"strategy": strategy, "members": _group_members(members, config)}
        _impl.save_config(config)
    return name


@_impl.app.post("/admin/transcription-groups", dependencies=[Depends(_impl.verify_admin), Depends(_verify_admin_form)])
async def save_transcription_group(
    name: str = Form(...),
    strategy: str = Form("fallback"),
    member: list[str] = Form(default=[]),
    update: bool = Form(False),
) -> RedirectResponse:
    name = store_transcription_group(name, strategy, _form_members(member), update=update)
    return RedirectResponse("/admin/groups?" + urlencode({"message": f"Saved speech-to-text group: {name}"}), 303)


@_impl.app.post("/admin/transcription-groups/delete", dependencies=[Depends(_impl.verify_admin), Depends(_verify_admin_form)])
async def delete_transcription_group(name: str = Form(...)) -> RedirectResponse:
    with _impl.config_lock:
        config = copy.deepcopy(_impl.config_data)
        if (config.get("transcription_groups") or {}).pop(name, None) is None:
            raise HTTPException(404, "Transcription group does not exist")
        _impl.save_config(config)
    return RedirectResponse("/admin/groups?" + urlencode({"message": f"Deleted speech-to-text group: {name}"}), 303)


def resolve_transcription_group(name: str, *, rotate: bool = True) -> list[dict[str, Any]] | None:
    with _impl.config_lock:
        group = (_impl.config_data.get("transcription_groups") or {}).get(name)
        if group is None:
            return None
        endpoints = []
        for member in group.get("members", []):
            provider = _live_provider(member["provider"])
            model = member["model"]
            if provider and provider.get("api_mode") == AUDIO_MODE and model in provider.get("models", []):
                endpoints.append({**provider, "model": model})
        strategy = group.get("strategy", "fallback")
    if not endpoints:
        raise HTTPException(503, f"Transcription group '{name}' has no available members")
    if rotate and strategy == "round_robin" and len(endpoints) > 1:
        key = ("transcription", name)
        with _impl.route_counters_lock:
            index = _impl.route_counters.get(key, 0) % len(endpoints)
            _impl.route_counters[key] = (index + 1) % len(endpoints)
        endpoints = endpoints[index:] + endpoints[:index]
    return endpoints


def resolve_audio_endpoints(model: str) -> list[dict[str, Any]]:
    """Resolve a client-facing model/group to transcription-capable providers."""
    explicit = resolve_transcription_group(model)
    if explicit is not None:
        return explicit
    import routing_preferences as routing
    preference = routing.for_request(_impl, model)
    if preference is not None and preference.provider_selection == "worker_only":
        raise HTTPException(503, "Worker Only group has no supported transcription backend")
    try:
        resolved = routing.apply(_impl.resolve_requested_model(model), preference)
    except HTTPException:
        if preference is not None:
            raise
        resolved = []

    endpoints: list[dict[str, Any]] = []
    for endpoint in resolved:
        provider = _live_provider(str(endpoint.get("name") or ""))
        merged = dict(provider or {})
        merged.update(endpoint)
        if str(merged.get("api_mode") or "") == AUDIO_MODE:
            endpoints.append(merged)

    # Direct fallback also preserves provider-only fields such as api_key_env.
    if not endpoints and preference is None:
        for provider in _impl.config_data.get("providers", []):
            if not isinstance(provider, dict):
                continue
            if str(provider.get("api_mode") or "") != AUDIO_MODE:
                continue
            models = [str(value) for value in provider.get("models", []) if value is not None]
            if model in models:
                endpoint = dict(provider)
                endpoint["model"] = model
                endpoints.append(endpoint)

    if not endpoints:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Transcription model '{model}' is not configured",
        )
    return endpoints


def transcription_headers(endpoint: dict[str, Any]) -> dict[str, str]:
    env_name = str(endpoint.get("api_key_env") or "").strip()
    api_key = os.getenv(env_name, "").strip() if env_name else ""
    if not api_key:
        api_key = str(endpoint.get("api_key") or "").strip()
    headers = {"Accept": "application/json", "User-Agent": "aiproxy/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _safe_insert_log(
    api_key_record: Any,
    requested_model: str,
    provider_name: str,
    provider_model: str,
    status_code_value: int,
    started_at: str,
    started_monotonic: float,
    filename: str,
    output: Optional[str] = None,
    error: Optional[str] = None,
    request_id: Optional[str] = None,
) -> None:
    try:
        ended_at = datetime.utcnow().isoformat()
        total_ms = (time.monotonic() - started_monotonic) * 1000
        if isinstance(api_key_record, dict) and api_key_record.get("playground"):
            filename, output, error = "[playground]", None, "[transcription failed]" if error else None
        api_key_value = api_key_record["key"]
        api_key_name = api_key_record["name"] if "name" in api_key_record.keys() else None
        _impl.insert_log(
            api_key_value,
            api_key_name,
            requested_model,
            requested_model,
            provider_name,
            provider_model,
            status_code_value,
            started_at,
            ended_at,
            ended_at,
            total_ms,
            total_ms,
            f"[audio transcription] {filename}",
            output,
            error,
            request_id=request_id, request_type="stt",
        )
    except Exception:
        # Logging must never break transcription.
        pass


@_impl.app.post("/v1/audio/transcriptions")
async def audio_transcriptions(
    file: UploadFile = File(...),
    model: str = Form(...),
    language: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    response_format: Optional[str] = Form(None),
    temperature: Optional[float] = Form(None),
    api_key_record: Any = Depends(_impl.validate_api_key),
) -> Response:
    requested_model = model.strip()
    if not requested_model:
        raise HTTPException(status_code=400, detail="Missing model")

    audio = await file.read(MAX_AUDIO_BYTES + 1)
    if not audio:
        raise HTTPException(status_code=400, detail="Audio file is empty")
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Audio file exceeds proxy limit of {MAX_AUDIO_BYTES} bytes",
        )

    endpoints = resolve_audio_endpoints(requested_model)
    last_error = ""
    request_id = uuid.uuid4().hex
    started_at = datetime.utcnow().isoformat()
    started_monotonic = time.monotonic()
    rate_limits = []
    rate_count = 0

    def fail(diagnostic, code=502, retry_after=None):
        _safe_insert_log(api_key_record, requested_model, provider_name, provider_model,
                         code, started_at, started_monotonic, file.filename or "audio.webm",
                         error=diagnostic, request_id=request_id)
        return _impl.JSONResponse({"detail": str(diagnostic), "error": {
            "message": str(diagnostic), **diagnostic.metadata()}}, status_code=code,
            headers={"X-Request-ID": request_id, **({"Retry-After": str(retry_after)} if retry_after is not None else {})})

    for endpoint in endpoints:
        provider_name = str(endpoint.get("name") or "unknown")
        provider_model = str(endpoint.get("model") or requested_model)
        target_url = resolve_audio_transcription_url(endpoint)
        data: dict[str, str] = {"model": provider_model}
        if language:
            data["language"] = language
        if prompt:
            data["prompt"] = prompt
        if response_format:
            data["response_format"] = response_format
        if temperature is not None:
            data["temperature"] = str(temperature)

        files = {
            "file": (
                file.filename or "audio.webm",
                audio,
                file.content_type or "application/octet-stream",
            )
        }

        try:
            if _impl.http_client is None:
                raise HTTPException(status_code=500, detail="HTTP client is not initialized")
            response = await _impl.http_client.post(
                target_url,
                data=data,
                files=files,
                headers=transcription_headers(endpoint),
                timeout=AUDIO_TIMEOUT_SECONDS,
            )
            body = response.content
            content_type = response.headers.get("content-type", "application/json")
            text = body.decode("utf-8", errors="replace")

            if 200 <= response.status_code < 300:
                error_policy.transcription(body, response_format)
                _safe_insert_log(
                    api_key_record,
                    requested_model,
                    provider_name,
                    provider_model,
                    response.status_code,
                    started_at,
                    started_monotonic,
                    file.filename or "audio.webm",
                    output=text[:12000], request_id=request_id,
                )
                return Response(content=body, status_code=response.status_code, media_type=content_type, headers={"X-Request-ID": request_id})

            if error_policy.ambiguous_status(response.status_code, text):
                return fail(error_policy.Diagnostic("execution_uncertain", upstream_status=response.status_code))
            last_error = error_policy.status_diagnostic(response.status_code, text) or error_policy.Diagnostic("provider_unavailable")
            if response.status_code == 429:
                rate_count += 1
                delay = _impl.reported_retry_after_seconds(response)
                if delay is not None:
                    _impl.collect_reported_retry(rate_limits, endpoint, delay)
            if response.status_code not in FALLBACK_STATUSES:
                _safe_insert_log(
                    api_key_record,
                    requested_model,
                    provider_name,
                    provider_model,
                    response.status_code,
                    started_at,
                    started_monotonic,
                    file.filename or "audio.webm",
                    error=last_error, request_id=request_id,
                )
                return Response(content=body, status_code=response.status_code, media_type=content_type, headers={"X-Request-ID": request_id})
        except error_policy.InvalidProviderResponse:
            return fail(error_policy.Diagnostic("invalid_provider_response"))
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_error = error_policy.transport(exc)
            if last_error.code == "execution_uncertain":
                return fail(last_error)
        except HTTPException:
            raise
        except Exception:
            return fail(error_policy.Diagnostic("execution_uncertain"))

    if rate_count == len(endpoints):
        retry = _impl.reported_provider_retry(rate_limits)
        return fail(last_error, 429, retry[0] if retry else None)
    if isinstance(last_error, error_policy.Diagnostic):
        return fail(last_error)
    last_endpoint = endpoints[-1]
    _safe_insert_log(
        api_key_record,
        requested_model,
        str(last_endpoint.get("name") or "unknown"),
        str(last_endpoint.get("model") or requested_model),
        502,
        started_at,
        started_monotonic,
        file.filename or "audio.webm",
        error=last_error, request_id=request_id,
    )
    raise HTTPException(status_code=502, detail=last_error or "All transcription providers failed")
