"""Opt-in, isolated configuration for OpenAI-compatible speech synthesis.

These providers are not part of chat pools or background provider probes. The
operator declares model/voice/language capabilities; no synthetic probe spends
upstream credits or claims that a voice's pronunciation has been verified.
"""
from __future__ import annotations

import os
import json
import re
from urllib.parse import urlparse, urlunparse

KEY = "speech_providers"
FORMATS = {"mp3", "wav"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z")
_LANG = re.compile(r"[a-z]{2,3}\Z")
GOOGLE_MODEL = "google-chirp3-hd"
GOOGLE_VOICES = {f"{locale}-Chirp3-HD-{name}": locale[:2]
                 for locale in ("sl-SI", "it-IT", "en-US")
                 for name in ("Achernar", "Aoede", "Leda", "Orus", "Charon", "Puck")}
_GOOGLE_PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]\Z")

AZURE_MODEL = "azure-standard-neural"
AZURE_VOICES = {
    "sl-SI-PetraNeural": "sl", "sl-SI-RokNeural": "sl",
    "it-IT-IrmaNeural": "it", "it-IT-LisandroNeural": "it",
    "it-IT-PalmiraNeural": "it", "it-IT-RinaldoNeural": "it",
    "en-US-JennyNeural": "en", "en-US-DavisNeural": "en",
    "en-US-EmmaNeural": "en", "en-US-BrianNeural": "en",
}
_AZURE_REGION = re.compile(r"[a-z][a-z0-9]{1,39}\Z")
_AZURE_RESOURCE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def speech_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048 or any(c.isspace() for c in value):
        raise ValueError("Invalid speech provider URL")
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid speech provider URL") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.params or port == 0):
        raise ValueError("Use an HTTP(S) URL without credentials, query or fragment")
    path = parsed.path.rstrip("/")
    if path.endswith("/audio/speech"):
        pass
    elif path.endswith("/v1"):
        path += "/audio/speech"
    elif path.endswith(("/audio/transcriptions", "/chat/completions", "/responses", "/models")):
        raise ValueError("Enter a speech synthesis endpoint, not a chat or transcription endpoint")
    else:
        path += "/v1/audio/speech"
    return urlunparse(parsed._replace(path=path))


def azure_url(region, resource=""):
    """Never send a resource key to an arbitrary host or accept an injected URL."""
    if not isinstance(region, str) or not _AZURE_REGION.fullmatch(region):
        raise ValueError("Enter an Azure region code, e.g. westeurope")
    if not isinstance(resource, str) or (resource and not _AZURE_RESOURCE.fullmatch(resource)):
        raise ValueError("Enter only the optional Azure resource subdomain name")
    if resource:
        return f"https://{resource}.cognitiveservices.azure.com/tts/cognitiveservices/v1"
    return f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1"


def azure_models():
    return [{"id": AZURE_MODEL,
             "voices": [{"id": voice, "languages": [language]} for voice, language in AZURE_VOICES.items()],
             "formats": ["mp3"], "supports_speed": True}]


def azure_provider(name, region, resource, api_key, api_key_env):
    return {"name": name, "kind": "azure", "region": region, "resource": resource,
            "api_key": api_key, "api_key_env": api_key_env, "models": azure_models()}


def google_models():
    return [{"id": GOOGLE_MODEL, "voices": [{"id": voice, "languages": [language]}
             for voice, language in GOOGLE_VOICES.items()], "formats": ["mp3"], "supports_speed": True}]


def google_service_account(raw, project):
    """Validate metadata and restrict OAuth destination before using credentials."""
    if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > 24000:
        raise ValueError("Invalid Google service-account credential")
    try:
        info = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Invalid Google service-account JSON") from None
    if (not isinstance(info, dict) or info.get("type") != "service_account"
            or info.get("project_id") != project
            or info.get("token_uri") != "https://oauth2.googleapis.com/token"
            or info.get("universe_domain", "googleapis.com") != "googleapis.com"
            or not isinstance(info.get("client_email"), str)
            or not info["client_email"].endswith("@" + project + ".iam.gserviceaccount.com")
            or not isinstance(info.get("private_key"), str) or not info["private_key"].startswith("-----BEGIN PRIVATE KEY-----")):
        raise ValueError("Use a service-account JSON key from the configured Google project")
    # Do not let unneeded URLs, delegates or quota project overrides cross the boundary.
    return {k: info[k] for k in ("type", "project_id", "client_email", "private_key", "token_uri")}


def google_provider(name, project, secret, env):
    return {"name": name, "kind": "google", "project": project,
            "service_account_json": secret, "service_account_env": env, "models": google_models()}


def credential(provider):
    if provider.get("kind") == "google":
        if provider.get("service_account_env"):
            return os.environ.get(provider["service_account_env"], "").strip()
        return provider.get("service_account_json", "").strip()
    if provider.get("api_key_env"):
        return os.environ.get(provider["api_key_env"], "").strip()
    return provider.get("api_key", "").strip()


def ready(provider):
    if provider.get("kind") == "google":
        try:
            google_service_account(credential(provider), provider["project"])
            return True
        except ValueError:
            return False
    return bool(credential(provider) or provider.get("no_auth") is True)


def validate_config(config):
    entries = config.get(KEY, [])
    if not isinstance(entries, list):
        raise ValueError("speech_providers must be a list")
    provider_ids, model_ids = set(), set()
    for provider in entries:
        fields = {"name", "url", "api_key", "api_key_env", "no_auth", "description", "models", "kind", "region", "resource", "project", "service_account_json", "service_account_env"}
        if not isinstance(provider, dict) or set(provider) - fields:
            raise ValueError("Invalid speech provider fields")
        name = provider.get("name")
        if not valid_id(name) or name in provider_ids:
            raise ValueError("Speech provider names must be valid and unique")
        provider_ids.add(name)
        kind = provider.get("kind", "openai")
        google_fields = {"project", "service_account_json", "service_account_env"}
        if kind != "google" and set(provider) & google_fields:
            raise ValueError("Google credential fields only apply to Google")
        if kind == "google":
            if set(provider) & {"api_key", "api_key_env", "no_auth", "url", "region", "resource"}:
                raise ValueError("Google uses service-account OAuth with an official endpoint")
            project = provider.get("project")
            if not isinstance(project, str) or not _GOOGLE_PROJECT.fullmatch(project):
                raise ValueError("Enter the Google Cloud project ID")
            secret, env = provider.get("service_account_json", ""), provider.get("service_account_env", "")
            if (not isinstance(secret, str) or not isinstance(env, str)
                    or (env and not _ENV.fullmatch(env)) or bool(secret.strip()) == bool(env)):
                raise ValueError("Choose one service-account credential mode")
            if secret.strip():
                google_service_account(secret, project)
            if provider.get("models") != google_models():
                raise ValueError("Google only supports the configured Chirp 3 HD catalog")
        elif kind == "azure":
            if "url" in provider or provider.get("no_auth"):
                raise ValueError("Azure uses an official endpoint and resource key")
            azure_url(provider.get("region"), provider.get("resource", ""))
            if provider.get("models") != azure_models():
                raise ValueError("Azure only supports the configured standard neural voice catalog")
        elif kind == "openai":
            if "region" in provider or "resource" in provider:
                raise ValueError("Azure region and resource are only valid for Azure")
            speech_url(provider.get("url"))
        else:
            raise ValueError("Unknown speech provider mode")
        key = provider.get("api_key", "")
        env = provider.get("api_key_env", "")
        unauthenticated = provider.get("no_auth", False)
        description = provider.get("description", "")
        if (not isinstance(key, str) or len(key) > 4096 or any(c in key for c in "\r\n")
                or not isinstance(env, str) or (env and not _ENV.fullmatch(env))
                or type(unauthenticated) is not bool
                or not isinstance(description, str) or len(description) > 2000):
            raise ValueError("Invalid speech provider settings")
        if kind != "google" and sum(bool(value) for value in (key.strip(), env, unauthenticated)) != 1:
            raise ValueError("Choose one credential mode: API key, server environment variable, or explicitly unauthenticated")
        models = provider.get("models")
        if not isinstance(models, list) or not models or len(models) > 100:
            raise ValueError("Configure at least one speech model (maximum 100)")
        for model in models:
            if not isinstance(model, dict) or set(model) - {"id", "voices", "formats", "supports_speed"}:
                raise ValueError("Invalid speech model fields")
            mid = model.get("id")
            if not valid_id(mid) or mid in model_ids:
                raise ValueError("Speech model IDs must be valid and unique across speech providers")
            model_ids.add(mid)
            if type(model.get("supports_speed", False)) is not bool:
                raise ValueError("supports_speed must be boolean")
            formats = model.get("formats", ["mp3"])
            if (not isinstance(formats, list) or not formats or len(formats) > 2
                    or not all(isinstance(fmt, str) and fmt in FORMATS for fmt in formats)
                    or len(set(formats)) != len(formats)):
                raise ValueError("Choose mp3 and/or wav response formats")
            voices = model.get("voices")
            if not isinstance(voices, list) or not voices or len(voices) > 100:
                raise ValueError("Configure at least one voice (maximum 100)")
            ids = set()
            for voice in voices:
                if not isinstance(voice, dict) or set(voice) != {"id", "languages"}:
                    raise ValueError("Voices must specify an ID and supported languages")
                vid = voice["id"]
                languages = voice["languages"]
                if not valid_id(vid) or vid in ids:
                    raise ValueError("Voice IDs must be valid and unique within a model")
                ids.add(vid)
                if (not isinstance(languages, list) or not languages or len(languages) > 50
                        or not all(isinstance(lang, str) and _LANG.fullmatch(lang) for lang in languages)
                        or len(set(languages)) != len(languages)):
                    raise ValueError("Declare unique lowercase language codes, such as sl, it, en")


def capabilities(config):
    validate_config(config)
    return [dict(id=model["id"], object="model", voices=model["voices"],
                 formats=model.get("formats", ["mp3"]), supports_speed=model.get("supports_speed", False))
            for provider in config.get(KEY, []) if ready(provider)
            for model in provider["models"]]
