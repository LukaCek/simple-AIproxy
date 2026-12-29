import os
import asyncio
import base64
import hashlib
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode, urlparse, urlunparse

import httpx
import error_policy
import json
import secrets
import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import background_jobs
import reasoning_policy as reasoning

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yml"
DB_PATH = BASE_DIR / "app.db"

app = FastAPI(title="LLM API Gateway")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
config_lock = threading.RLock()
config_data: Dict[str, Any] = {}
http_client: Optional[httpx.AsyncClient] = None
watchdog_observer: Optional[Observer] = None
oauth_state_store: Dict[str, Dict[str, Any]] = {}
route_counters: Dict[str | tuple[str, str], int] = {}
route_counters_lock = threading.Lock()
provider_cooldowns: Dict[str, float] = {}
provider_cooldowns_lock = threading.Lock()
PROVIDER_REPORTED_RETRY_SCOPE = "reported-retry-after"
playground_jobs: Dict[str, Dict[str, Any]] = {}
playground_jobs_lock = threading.Lock()
PROVIDER_TEST_TIMEOUT_SECONDS = 3600.0
UPSTREAM_REQUEST_TIMEOUT_SECONDS = float(os.getenv("AIPROXY_UPSTREAM_TIMEOUT_SECONDS", "3600"))
PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS = float(os.getenv("AIPROXY_PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS", "60"))
PROVIDER_TIMEOUT_COOLDOWN_SECONDS = float(os.getenv("AIPROXY_PROVIDER_TIMEOUT_COOLDOWN_SECONDS", "30"))
PROVIDER_TRANSIENT_COOLDOWN_SECONDS = float(os.getenv("AIPROXY_PROVIDER_TRANSIENT_COOLDOWN_SECONDS", "20"))
FREE_POOL_UNAVAILABLE_COOLDOWN_SECONDS = float(os.getenv("AIPROXY_FREE_POOL_UNAVAILABLE_COOLDOWN_SECONDS", "300"))
MIN_COMPLETION_TOKENS = int(os.getenv("AIPROXY_MIN_COMPLETION_TOKENS", "1024"))
OLLAMA_DISABLE_THINKING = os.getenv("AIPROXY_OLLAMA_DISABLE_THINKING", "false").lower() not in {"0", "false", "no"}

admin_security = HTTPBasic()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")


def verify_admin(credentials: HTTPBasicCredentials = Depends(admin_security)) -> None:
    is_valid_username = secrets.compare_digest(credentials.username, ADMIN_USERNAME)
    is_valid_password = secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    if not (is_valid_username and is_valid_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Basic"},
        )


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_database() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    background_jobs.init_job_schema(DB_PATH)
    from google_speech import init_ledger
    init_ledger(DB_PATH)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS API_Keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS Logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key TEXT,
                api_key_name TEXT,
                request_id TEXT,
                requested_model TEXT,
                group_name TEXT,
                provider_name TEXT,
                provider_model TEXT,
                status_code INTEGER,
                started_at TEXT,
                first_response_at TEXT,
                ended_at TEXT,
                first_response_ms REAL,
                total_ms REAL,
                prompt TEXT,
                output TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                stream_outcome TEXT NOT NULL DEFAULT 'not_streamed'
            )
            """
        )
        cursor.execute("PRAGMA table_info(Logs)")
        existing_columns = {row[1] for row in cursor.fetchall()}
        migrations = {
            "api_key_name": "TEXT",
            "request_id": "TEXT",
            "requested_model": "TEXT",
            "first_response_at": "TEXT",
            "first_response_ms": "REAL",
            "total_ms": "REAL",
            "prompt": "TEXT",
            "output": "TEXT",
            "stream_outcome": "TEXT NOT NULL DEFAULT 'not_streamed'",
            "retry_after_seconds": "INTEGER",
            "retry_at_utc": "TEXT",
            "quota_limit": "TEXT",
            "quota_retry_stage": "TEXT",
            "request_type": "TEXT",
        }
        for column, column_type in migrations.items():
            if column not in existing_columns:
                cursor.execute(f"ALTER TABLE Logs ADD COLUMN {column} {column_type}")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_logs_request_id ON Logs(request_id)")
        for columns in ("api_key_name, id", "requested_model, id", "provider_name, provider_model, id", "request_type, id"):
            if set(columns.split(", ")).issubset(existing_columns | set(migrations)):
                index = columns.replace(", ", "_")
                cursor.execute(f"CREATE INDEX IF NOT EXISTS idx_logs_filter_{index} ON Logs({columns})")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS ProviderAttempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT NOT NULL,
                attempt_no INTEGER NOT NULL,
                requested_model TEXT,
                provider_name TEXT,
                provider_model TEXT,
                status_code INTEGER,
                action TEXT NOT NULL,
                error TEXT,
                started_at TEXT,
                ended_at TEXT,
                total_ms REAL,
                created_at TEXT NOT NULL
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_provider_attempts_request_id "
            "ON ProviderAttempts(request_id, attempt_no)"
        )
        attempt_columns = {row[1] for row in cursor.execute("PRAGMA table_info(ProviderAttempts)")}
        for column, kind in zip(reasoning.ATTEMPT_FIELDS, ("TEXT", "TEXT", "INTEGER")):
            if column not in attempt_columns:
                cursor.execute(f"ALTER TABLE ProviderAttempts ADD COLUMN {column} {kind}")
        for column in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens"):
            if column not in attempt_columns:
                cursor.execute(f"ALTER TABLE ProviderAttempts ADD COLUMN {column} INTEGER")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_logs_usage_time ON Logs(created_at)")
        # Health is observational; indexes are shared with the existing audit.
        from provider_health import install_indexes
        install_indexes(conn)
        conn.commit()


def load_config() -> Dict[str, Any]:
    with config_lock:
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(f"Missing config file: {CONFIG_PATH}")
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        from routing_preferences import validate_config
        data = normalize_config_schema(data)
        validate_config(data)
        from speech_config import validate_config as validate_speech_config
        validate_speech_config(data)
        reasoning.validate(data)
        return data


def save_config(data: Dict[str, Any]) -> None:
    from routing_preferences import validate_config
    validate_config(data)
    from speech_config import validate_config as validate_speech_config
    validate_speech_config(data)
    reasoning.validate(data)
    with config_lock:
        with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
            yaml.safe_dump(data, handle, sort_keys=False)
        global config_data
        config_data = data


async def discover_models(base_url: str, api_key: str) -> List[str]:
    """Attempt to discover available model ids from a provider's models endpoint.

    Tries a few common candidate URLs and parses several response shapes.
    Returns a list of model id strings (may be empty on failure).
    """
    if not base_url:
        return []
    candidates: List[str] = []
    base = base_url.rstrip("/")
    candidates.append(base + "/v1/models")
    candidates.append(base + "/models")
    try:
        parsed = urlparse(base_url)
        root = urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))
        candidates.append(root.rstrip("/") + "/v1/models")
        candidates.append(root.rstrip("/") + "/models")
        candidates.append(root.rstrip("/") + "/api/tags")
    except Exception:
        pass

    headers = {"User-Agent": "llm-proxy/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    found: List[str] = []
    for url in candidates:
        try:
            resp = await http_client.get(url, headers=headers, timeout=10.0)
        except Exception:
            continue
        if resp.status_code != 200:
            continue
        try:
            data = resp.json()
        except Exception:
            # not JSON
            continue

        # data could be: {"data": [{"id": "..."}, ...]}, {"models": [...]}, or a flat list
        candidates_list: List[str] = []
        if isinstance(data, dict):
            if isinstance(data.get("data"), list):
                for item in data.get("data", []):
                    if isinstance(item, dict):
                        v = item.get("id") or item.get("name")
                        if v:
                            candidates_list.append(str(v))
                    elif isinstance(item, str):
                        candidates_list.append(item)
            if not candidates_list and isinstance(data.get("models"), list):
                for item in data.get("models", []):
                    if isinstance(item, dict):
                        v = item.get("id") or item.get("name")
                        if v:
                            candidates_list.append(str(v))
                    elif isinstance(item, str):
                        candidates_list.append(item)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    v = item.get("id") or item.get("name")
                    if v:
                        candidates_list.append(str(v))
                elif isinstance(item, str):
                    candidates_list.append(item)

        # dedupe while preserving order
        for m in candidates_list:
            if m and m not in found:
                found.append(m)

        if found:
            break

    return found


def normalize_config_schema(data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {"providers": [], "groups": {}}

    if "providers" not in data:
        providers: List[Dict[str, Any]] = []
        provider_names: Dict[str, Dict[str, Any]] = {}
        groups = data.get("groups", {})
        new_groups: Dict[str, Any] = {}
        if isinstance(groups, dict):
            for group_name, group in groups.items():
                if not isinstance(group, dict):
                    continue
                members: List[Dict[str, Any]] = []
                for endpoint in group.get("endpoints", []):
                    if not isinstance(endpoint, dict):
                        continue
                    provider_name = str(endpoint.get("name", "")).strip()
                    if not provider_name:
                        continue
                    model_name = endpoint.get("model") or provider_name
                    if provider_name not in provider_names:
                        provider = {
                            "name": provider_name,
                            "url": endpoint.get("url", ""),
                            "api_key": endpoint.get("api_key", ""),
                            "description": endpoint.get("description", ""),
                            "models": [model_name] if model_name else [],
                        }
                        provider_names[provider_name] = provider
                        providers.append(provider)
                    else:
                        provider = provider_names[provider_name]
                        if model_name and model_name not in provider.get("models", []):
                            provider["models"].append(model_name)
                    members.append({"provider": provider_name, "model": model_name})
                new_groups[group_name] = {
                    "description": group.get("description", ""),
                    "members": members,
                }
        data["providers"] = providers
        data["groups"] = new_groups

    if isinstance(data.get("providers"), list):
        normalized_providers: List[Dict[str, Any]] = []
        for provider in data.get("providers", []):
            if not isinstance(provider, dict):
                continue
            models = provider.get("models")
            if models is None:
                maybe_model = provider.get("model")
                provider["models"] = [maybe_model] if maybe_model else []
            elif not isinstance(models, list):
                provider["models"] = [models]
            provider["models"] = [str(item) for item in provider.get("models", []) if item is not None and str(item).strip()]
            provider.setdefault("api_mode", "openai_chat_completions")
            normalized_providers.append(provider)
        data["providers"] = normalized_providers

    groups = data.get("groups", {})
    if not isinstance(groups, dict):
        data["groups"] = {}
        groups = data["groups"]
    if isinstance(groups, dict):
        for group in groups.values():
            if not isinstance(group, dict):
                continue
            if "members" not in group and "endpoints" in group:
                members: List[Dict[str, Any]] = []
                for endpoint in group.get("endpoints", []):
                    if not isinstance(endpoint, dict):
                        continue
                    members.append({
                        "provider": endpoint.get("name"),
                        "model": endpoint.get("model") or endpoint.get("name"),
                    })
                group["members"] = members
                group.pop("endpoints", None)
    profiles = data.get("model_profiles", {})
    if profiles is None:
        data["model_profiles"] = {}
    elif isinstance(profiles, list):
        data["model_profiles"] = {str(item.get("name")): item for item in profiles if isinstance(item, dict) and item.get("name")}
    elif not isinstance(profiles, dict):
        data["model_profiles"] = {}
    for profile_name, profile in list(data.get("model_profiles", {}).items()):
        if not isinstance(profile, dict):
            data["model_profiles"].pop(profile_name, None)
            continue
        profile.setdefault("type", "llamacpp_rpc")
        profile.setdefault("worker_type", f"{profile.get('type')}_worker" if not str(profile.get("type", "")).endswith("_worker") else profile.get("type"))
        profile.setdefault("timeout_seconds", 21600)
        profile.setdefault("max_parallel_jobs", 1)
        profile.setdefault("max_attempts", 1)
        profile.setdefault("retry_delay_seconds", 60)
    return data


def reload_config() -> None:
    global config_data
    try:
        new_data = load_config()
        with config_lock:
            config_data = new_data
        print("config.yml reloaded from disk")
    except Exception as exc:
        print(f"Failed to reload config: {exc}")


class ConfigFileHandler(FileSystemEventHandler):
    def on_modified(self, event: Any) -> None:
        if not event.src_path.endswith("config.yml"):
            return
        reload_config()


@app.on_event("startup")
async def startup() -> None:
    global http_client, watchdog_observer, config_data
    init_database()
    config_data = load_config()
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(UPSTREAM_REQUEST_TIMEOUT_SECONDS, connect=10.0),
        limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
    )
    watchdog_observer = Observer()
    handler = ConfigFileHandler()
    watchdog_observer.schedule(handler, str(CONFIG_PATH.parent), recursive=False)
    watchdog_observer.start()


@app.on_event("shutdown")
async def shutdown() -> None:
    global http_client, watchdog_observer
    if http_client is not None:
        await http_client.aclose()
    if watchdog_observer is not None:
        watchdog_observer.stop()
        watchdog_observer.join()


def get_api_key_record(api_key: str) -> Optional[sqlite3.Row]:
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM API_Keys WHERE key = ?", (api_key.strip(),))
        return cursor.fetchone()


async def validate_api_key(request: Request) -> sqlite3.Row:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing Bearer token", headers={"WWW-Authenticate": "Bearer"})
    token = authorization.split("Bearer ", 1)[1].strip()
    record = get_api_key_record(token)
    if record is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key", headers={"WWW-Authenticate": "Bearer"})
    return record


def list_api_keys() -> List[Dict[str, Any]]:
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, key, created_at FROM API_Keys ORDER BY created_at DESC")
        return [dict(row) for row in cursor.fetchall()]


def truncate_text(value: Any, limit: int = 12000) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


def format_provider_exception(exc: Exception) -> str:
    message = str(exc).strip()
    if message:
        return f"{exc.__class__.__name__}: {message}"
    return exc.__class__.__name__


def provider_cooldown_key(endpoint: Dict[str, Any]) -> str:
    return f"{endpoint.get('name', '')}::{endpoint.get('model', '')}"


def provider_cooldown_remaining(endpoint: Dict[str, Any], *, scope: str = "") -> float:
    key = provider_cooldown_key(endpoint)
    if scope:
        key = f"{scope}::{key}"
    now = time.monotonic()
    with provider_cooldowns_lock:
        expires_at = provider_cooldowns.get(key)
        if expires_at is None:
            return 0.0
        remaining = expires_at - now
        if remaining <= 0:
            provider_cooldowns.pop(key, None)
            return 0.0
        return remaining


def set_provider_cooldown(endpoint: Dict[str, Any], seconds: float, *, scope: str = "") -> None:
    duration = max(0.0, float(seconds))
    if duration <= 0:
        return
    key = provider_cooldown_key(endpoint)
    if scope:
        key = f"{scope}::{key}"
    expires_at = time.monotonic() + duration
    with provider_cooldowns_lock:
        provider_cooldowns[key] = max(provider_cooldowns.get(key, 0.0), expires_at)


def clear_provider_cooldown(endpoint: Dict[str, Any]) -> None:
    with provider_cooldowns_lock:
        key = provider_cooldown_key(endpoint)
        provider_cooldowns.pop(key, None)
        provider_cooldowns.pop(f"{PROVIDER_REPORTED_RETRY_SCOPE}::{key}", None)
        provider_cooldowns.pop(f"{FREE_POOL_UNAVAILABLE_SCOPE}::{key}", None)


def reported_retry_after_seconds(response: httpx.Response) -> Optional[float]:
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    if re.fullmatch(r"[0-9]{1,10}", value):
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            return None
        return max(0.0, retry_at.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def collect_reported_retry(retry_deadlines, endpoint, remaining):
    if remaining is not None:
        retry_deadlines.append((time.monotonic() + remaining, endpoint))


def reported_provider_retry(retry_deadlines):
    if not retry_deadlines:
        return None
    deadline, endpoint = min(retry_deadlines, key=lambda item: item[0])
    delay = max(0, math.ceil(deadline - time.monotonic()))
    return delay, endpoint


def apply_provider_cooldown_from_response(
    endpoint: Dict[str, Any], response: httpx.Response, *, retry_deadlines=None
) -> float:
    status_code = int(response.status_code)
    reported = None
    if status_code == 429:
        if endpoint.get("api_mode") == "codex_responses" and "codex_note_error" in globals():
            # Codex registry applies an account/model-specific reset.
            return 0
        reported = reported_retry_after_seconds(response)
        seconds = reported if reported is not None else PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS
        if reported is not None:
            set_provider_cooldown(endpoint, reported, scope=PROVIDER_REPORTED_RETRY_SCOPE)
            if retry_deadlines is not None:
                collect_reported_retry(retry_deadlines, endpoint, reported)
    elif status_code == 408:
        seconds = PROVIDER_TIMEOUT_COOLDOWN_SECONDS
    elif status_code in {500, 502, 503, 504}:
        seconds = PROVIDER_TRANSIENT_COOLDOWN_SECONDS
    else:
        seconds = 0.0
    if seconds > 0:
        set_provider_cooldown(endpoint, seconds)
    return seconds


def is_ollama_endpoint(endpoint: Dict[str, Any]) -> bool:
    marker = " ".join(str(endpoint.get(key, "")) for key in ("name", "url", "api_mode", "type", "provider_type"))
    return "ollama" in marker.lower()


def clamp_completion_token_limit(payload: Dict[str, Any]) -> None:
    if MIN_COMPLETION_TOKENS <= 0:
        return
    for field in ("max_tokens", "max_completion_tokens"):
        value = payload.get(field)
        if value is None:
            continue
        try:
            numeric = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < numeric < MIN_COMPLETION_TOKENS:
            payload[field] = MIN_COMPLETION_TOKENS


def prepare_provider_chat_payload(payload: Dict[str, Any], endpoint: Dict[str, Any], provider_model: str) -> Dict[str, Any]:
    provider_payload = dict(payload)
    provider_payload["model"] = provider_model
    # The global minimum is for upstream providers. A limited CPU worker must
    # honor small completion caps; inflating 64 tokens to 1024 can take minutes.
    if endpoint.get("api_mode") != "compute_worker":
        clamp_completion_token_limit(provider_payload)
    # Ollama thinking/reasoning models can spend a small Home Assistant token
    # budget entirely in `message.reasoning`, then return empty content with
    # finish_reason=length. Keep thinking enabled by default and solve the HA
    # issue by raising tiny token limits; operators can still opt out with
    # AIPROXY_OLLAMA_DISABLE_THINKING=true.
    if OLLAMA_DISABLE_THINKING and is_ollama_endpoint(endpoint) and "think" not in provider_payload:
        provider_payload["think"] = False
    return provider_payload


def estimate_request_tokens(payload: Dict[str, Any]) -> int:
    """Return a deliberately rough token estimate for preflight routing.

    The estimate is only used to skip a provider when a request is well over a
    published free-tier TPM/context limit. A safety margin in
    provider_preflight_skip_reason prevents borderline requests from being
    rejected based on this heuristic.
    """
    estimate_payload = dict(payload)
    estimate_payload.pop("model", None)
    estimate_payload.pop("stream", None)
    estimate_payload.pop("background", None)
    output_budget = 0
    for field in ("max_completion_tokens", "max_tokens"):
        value = estimate_payload.pop(field, None)
        try:
            numeric = int(value)
        except (TypeError, ValueError):
            continue
        if numeric > output_budget:
            output_budget = numeric
    serialized = json.dumps(estimate_payload, ensure_ascii=False, separators=(",", ":"))
    input_estimate = max(1, (len(serialized.encode("utf-8")) + 3) // 4)
    return input_estimate + max(0, output_budget)


def provider_preflight_skip_reason(payload: Dict[str, Any], endpoint: Dict[str, Any]) -> Optional[str]:
    metadata = endpoint.get("model_metadata")
    if not isinstance(metadata, dict) or not metadata:
        return None
    estimated_tokens = estimate_request_tokens(payload)
    # The approximation above intentionally needs to exceed the published limit
    # by 15% before routing is skipped. This avoids treating borderline token
    # estimates as authoritative while still catching obviously oversized calls.
    margin = 1.15

    free_limits = metadata.get("free_limits")
    if isinstance(free_limits, dict):
        try:
            tpm = int(free_limits.get("tpm") or 0)
        except (TypeError, ValueError):
            tpm = 0
        if tpm > 0 and estimated_tokens > int(tpm * margin):
            return error_policy.Diagnostic("request_token_limit_exceeded", estimated_tokens=estimated_tokens, limit_tokens=tpm)

    try:
        context_tokens = int(metadata.get("context_tokens") or 0)
    except (TypeError, ValueError):
        context_tokens = 0
    if context_tokens > 0 and estimated_tokens > int(context_tokens * margin):
        return error_policy.Diagnostic("context_length_exceeded", estimated_tokens=estimated_tokens, limit_tokens=context_tokens)
    return None


def payload_without_reasoning_content(payload: Dict[str, Any]) -> Dict[str, Any]:
    sanitized = dict(payload)
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return sanitized
    changed = False
    sanitized_messages: List[Any] = []
    for message in messages:
        if isinstance(message, dict) and "reasoning_content" in message:
            cleaned = dict(message)
            cleaned.pop("reasoning_content", None)
            sanitized_messages.append(cleaned)
            changed = True
        else:
            sanitized_messages.append(message)
    if changed:
        sanitized["messages"] = sanitized_messages
    return sanitized


def is_unsupported_reasoning_content_error(status_code: int, error_text: str) -> bool:
    if status_code == 400:
        lower = (error_text or "").lower()
        return "reasoning_content" in lower and ("unsupported" in lower or "not supported" in lower)
    if status_code != 422:
        return False
    # Mistral's validation response includes the rejected field in loc.
    # Never infer a rejection from the echoed input (which can contain arbitrary text).
    try:
        body = json.loads(error_text)
    except (TypeError, ValueError):
        return False
    envelopes = body if isinstance(body, list) else [body]
    for envelope in envelopes:
        if not isinstance(envelope, dict):
            continue
        details = envelope.get("detail")
        if not isinstance(details, list):
            continue
        for error in details:
            if not isinstance(error, dict) or error.get("type") != "extra_forbidden":
                continue
            loc = error.get("loc")
            if isinstance(loc, list) and "messages" in loc and loc[-1:] == ["reasoning_content"]:
                return True
    return False


FREE_POOL_CLIENT_ERROR_STATUSES = frozenset({400, 404, 410, 422})
FREE_POOL_UNAVAILABLE_SCOPE = "free-pool-unavailable"


def free_pool_unavailable_cooldown(endpoint: Dict[str, Any], status_code: int, error_text: str) -> None:
    """Temporarily skip a gone endpoint or an explicitly missing model in the free pool.

    A generic 404 may be request-specific. Fall back without quarantining it.
    Use only structured error fields, never echoed input or arbitrary JSON text.
    Expiration allows demand-driven rechecking; no extra provider requests.
    """
    unavailable = status_code == 410
    if status_code == 404:
        try:
            body = json.loads(error_text)
        except (TypeError, ValueError):
            return
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            code = str(error.get("code") or "").lower()
            kind = str(error.get("type") or "").lower()
            message = str(error.get("message") or "").lower()
            unavailable = (
                code in {"model_not_found", "model_not_available", "model_not_supported", "unknown_model"}
                or kind in {"model_not_found", "model_not_available", "unknown_model"}
                or message.strip().rstrip(".") in {"model not found", "model does not exist", "unknown model", "model no longer available"}
            )
    if unavailable:
        set_provider_cooldown(
            endpoint, FREE_POOL_UNAVAILABLE_COOLDOWN_SECONDS, scope=FREE_POOL_UNAVAILABLE_SCOPE
        )


def free_pool_unavailable_response() -> JSONResponse:
    """The public alias exists even when its upstream endpoints do not."""
    return JSONResponse(
        status_code=503,
        content={"error": {"message": "Free model pool temporarily unavailable; retry later.",
                           "type": "server_error", "code": "free_pool_unavailable"}},
    )


def free_pool_can_fallback_bad_request(model: str, payload: Dict[str, Any], endpoint_count: int) -> bool:
    """Allow upstream 400/404/410/422 errors only in the explicitly selected free pool.

    A valid chat request can be rejected by one model's tool/schema dialect.
    Do not change direct model or other group semantics, and do not fan out
    obviously malformed chat envelopes. The configured candidate list remains
    the retry bound; no fields or tool history are discarded.
    """
    if model != "free-models" or endpoint_count < 1:
        return False
    with config_lock:
        group = config_data.get("groups", {}).get(model, {})
        if not isinstance(group, dict) or group.get("strategy") != "fallback":
            return False
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    if any(
        not isinstance(message, dict)
        or message.get("role") not in ("system", "developer", "user", "assistant", "tool", "function")
        or ("content" not in message and not message.get("tool_calls") and not message.get("function_call"))
        for message in messages
    ):
        return False
    if "tools" in payload and payload["tools"] is not None and not isinstance(payload["tools"], list):
        return False
    return True


def extract_prompt(payload: Dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        return ""
    if payload.get("messages") is not None:
        return truncate_text(payload.get("messages"))
    return truncate_text(payload.get("prompt", ""))


def extract_output_from_chat_payload(data: Any) -> str:
    if not isinstance(data, dict):
        return truncate_text(data)
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        parts: List[str] = []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            content = message.get("content") or delta.get("content")
            if content:
                parts.append(str(content))
        if parts:
            return truncate_text("".join(parts))
    return truncate_text(data)


def _log_text_from_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: List[str] = []
        for part in value:
            if not isinstance(part, dict):
                continue
            text = part.get("text") or part.get("value")
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts)
    return ""


def extract_log_output_from_chat_payload(data: Any) -> str:
    """Extract human-visible output for request logs without dumping protocol JSON."""
    if not isinstance(data, dict):
        return truncate_text(data)

    texts: List[str] = []
    tool_names: List[str] = []
    choices = data.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}

        for container in (message, delta):
            content = _log_text_from_content(container.get("content"))
            if content:
                texts.append(content)

            calls = container.get("tool_calls")
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = function.get("name")
                if isinstance(name, str) and name and name not in tool_names:
                    tool_names.append(name)

            function_call = container.get("function_call")
            if isinstance(function_call, dict):
                name = function_call.get("name")
                if isinstance(name, str) and name and name not in tool_names:
                    tool_names.append(name)

    if texts:
        return truncate_text("".join(texts))
    if tool_names:
        return truncate_text(f"[tool_calls: {', '.join(tool_names)}]")
    return ""


def extract_output_from_body(content: bytes, content_type: str = "") -> str:
    text = content.decode("utf-8", errors="replace")
    if "text/event-stream" in (content_type or "").lower():
        parts: List[str] = []
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            data_text = line[5:].strip()
            if not data_text or data_text == "[DONE]":
                continue
            try:
                extracted = extract_log_output_from_chat_payload(json.loads(data_text))
            except Exception:
                # Preserve genuinely plain-text SSE data, but never copy malformed
                # JSON/protocol blobs into the human-readable output column.
                stripped = data_text.lstrip()
                extracted = "" if stripped.startswith(("{", "[")) else data_text
            if extracted:
                parts.append(extracted)
        return truncate_text("".join(parts))

    try:
        return extract_log_output_from_chat_payload(json.loads(text))
    except Exception:
        return truncate_text(text)



def list_logs(limit: int = 200) -> List[Dict[str, Any]]:
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, api_key, api_key_name, request_id, requested_model, group_name, provider_name, provider_model,
                   status_code, started_at, first_response_at, ended_at, first_response_ms, total_ms,
                   prompt, output, error, created_at, stream_outcome,
                   retry_after_seconds, retry_at_utc, quota_limit, quota_retry_stage, request_type,
            """ + reasoning.log_columns() + """
            FROM Logs ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        )
        rows = [dict(row) for row in cursor.fetchall()]
    return format_log_rows(rows)


def format_log_rows(rows):
    for row in rows:
        if row.get("total_ms") is not None:
            row["duration"] = f"{float(row['total_ms']) / 1000:.2f}s"
        else:
            try:
                start_dt = datetime.fromisoformat(row["started_at"]) if row["started_at"] else None
                end_dt = datetime.fromisoformat(row["ended_at"]) if row["ended_at"] else None
                row["duration"] = f"{(end_dt - start_dt).total_seconds():.2f}s" if start_dt and end_dt else "-"
            except Exception:
                row["duration"] = "-"
        row["first_response"] = f"{float(row['first_response_ms']) / 1000:.2f}s" if row.get("first_response_ms") is not None else "-"
        key = row.pop("api_key", None) or ""
        row["api_key_display"] = row.get("api_key_name") or "-"
        row["api_key_hash"] = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else "-"
        row["type"] = {"chat": "Chat", "tts": "TTS", "stt": "STT"}.get(row.get("request_type"), "Unknown")
        row["request_id"] = row.get("request_id") or f"log-{row.get('id')}"
        row["modal_payload"] = {k: v for k, v in row.items() if k not in {"api_key", "modal_payload"}}
    return rows


def insert_log(
    api_key: Optional[str],
    api_key_name: Optional[str],
    requested_model: str,
    group_name: str,
    provider_name: str,
    provider_model: str,
    status_code: int,
    started_at: str,
    first_response_at: Optional[str],
    ended_at: str,
    first_response_ms: Optional[float],
    total_ms: Optional[float],
    prompt: Optional[str],
    output: Optional[str],
    error: Optional[str],
    request_id: Optional[str] = None,
    stream_outcome: str = "not_streamed",
    retry_after_seconds: Optional[int] = None,
    retry_at_utc: Optional[str] = None,
    quota_limit: Optional[str] = None,
    quota_retry_stage: Optional[str] = None,
    request_type: str = "chat",
) -> None:
    if request_type not in ("chat", "tts", "stt", "unknown"):
        raise ValueError("Unsupported request type")
    if stream_outcome not in ("not_streamed", "completed", "cancelled", "interrupted"):
        raise ValueError("Unsupported stream outcome")
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO Logs (
                api_key, api_key_name, request_id, requested_model, group_name, provider_name, provider_model,
                status_code, started_at, first_response_at, ended_at, first_response_ms, total_ms,
                prompt, output, error, created_at, stream_outcome,
                retry_after_seconds, retry_at_utc, quota_limit, quota_retry_stage, request_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                api_key,
                api_key_name,
                request_id,
                requested_model,
                group_name,
                provider_name,
                provider_model,
                status_code,
                started_at,
                first_response_at,
                ended_at,
                first_response_ms,
                total_ms,
                truncate_text(prompt or ""),
                truncate_text(output or ""),
                truncate_text(error_policy.persist(error) or "", 4000) if error else None,
                datetime.utcnow().isoformat(),
                stream_outcome,
                retry_after_seconds, retry_at_utc, quota_limit, quota_retry_stage, request_type,
            ),
        )
        conn.commit()


def log_codex_quota_retry(
    retry: JSONResponse, api_key_record, requested_model: str, started_at: str, *,
    request_id: Optional[str] = None, provider: str = "", provider_model: str = "",
    total_ms: Optional[float] = None,
) -> JSONResponse:
    # A cached rejection has no upstream provider attempt. Keep the client's
    # exact response evidence without storing the rejected request content.
    stage = "after_attempts" if request_id else "before_dispatch"
    request_id = request_id or uuid.uuid4().hex
    try:
        insert_log(
            api_key_record["key"], api_key_record["name"] if "name" in api_key_record.keys() else None,
            requested_model, requested_model, provider, provider_model, 429,
            started_at, None, datetime.utcnow().isoformat(), None, total_ms, None, None,
            "Codex quota exhausted for the requested model", request_id=request_id,
            retry_after_seconds=retry.retry_after_seconds, retry_at_utc=retry.retry_at_utc,
            quota_limit=retry.quota_limit, quota_retry_stage=stage,
        )
    except sqlite3.Error:
        # Keep the client on the known retry schedule if the log is unavailable.
        logging.getLogger(__name__).warning("Could not write Codex quota retry metadata")
    retry.headers["X-Request-ID"] = request_id
    return retry


def insert_provider_attempt(
    request_id: str,
    attempt_no: int,
    requested_model: str,
    provider_name: str,
    provider_model: str,
    status_code: Optional[int],
    action: str,
    error: Optional[str],
    started_at: str,
    ended_at: str,
    total_ms: Optional[float],
    *,
    health_category: Optional[str] = None,
    requested_reasoning_effort: Optional[str] = None,
    sent_reasoning_effort: Optional[str] = None,
    reasoning_tokens: Optional[int] = None,
    reported_usage: Optional[Dict[str, Any]] = None,
) -> None:
    usage = reported_usage or {}

    def measured(name):
        value = usage.get(name)
        return value if type(value) is int and 0 <= value <= 10**12 else None

    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO ProviderAttempts (
                request_id, attempt_no, requested_model, provider_name,
                provider_model, status_code, action, error, started_at,
                ended_at, total_ms, created_at, health_category,
                requested_reasoning_effort, sent_reasoning_effort, reasoning_tokens,
                input_tokens, output_tokens, cached_input_tokens, total_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                attempt_no,
                requested_model,
                provider_name,
                provider_model,
                status_code,
                action,
                truncate_text(error_policy.persist(error) or "", 4000) if error else None,
                started_at,
                ended_at,
                total_ms,
                datetime.utcnow().isoformat(),
                health_category if health_category in ("timeout", "network") else None,
                reasoning.clean(requested_reasoning_effort),
                reasoning.clean(sent_reasoning_effort),
                reasoning_tokens if type(reasoning_tokens) is int and 0 <= reasoning_tokens <= 10**12 else None,
                measured("input_tokens"), measured("output_tokens"),
                measured("cached_input_tokens"), measured("total_tokens"),
            ),
        )
        conn.commit()


def create_api_key(name: str) -> str:
    token = uuid.uuid4().hex
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO API_Keys (name, key, created_at) VALUES (?, ?, ?)", (name.strip(), token, datetime.utcnow().isoformat()))
        conn.commit()
    return token


def delete_api_key(key_id: int) -> None:
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM API_Keys WHERE id = ?", (key_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"API key '{key_id}' not found")
        conn.commit()


def oauth_provider_connected(provider: Dict[str, Any]) -> bool:
    """Return whether an OAuth provider has usable server-side credentials.

    A provider counts as connected only when it has credentials and has not been
    marked reauth-required by a failed refresh/upstream token_expired response.
    """
    if provider.get("oauth_reauth_required"):
        return False
    access_token = str(provider.get("access_token") or provider.get("api_key") or "").strip()
    refresh_token = str(provider.get("refresh_token") or "").strip()
    if refresh_token:
        return True
    if not access_token:
        return False
    expires_at = parse_expires_at(provider.get("expires_at"))
    if expires_at is not None and expires_at <= time.time():
        return False
    return True



def latest_provider_token_expired_error(provider_name: str) -> str:
    try:
        with get_db_connection() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT status_code, error FROM Logs WHERE provider_name = ? ORDER BY id DESC LIMIT 1",
                (provider_name,),
            ).fetchone()
    except Exception:
        return ""
    if row is None:
        return ""
    error_text = str(row["error"] or "")
    if response_indicates_token_expired(int(row["status_code"] or 0), error_text):
        return codex_reauth_message(provider_name)
    return ""

def get_providers() -> List[Dict[str, Any]]:
    providers_list: List[Dict[str, Any]] = []
    with config_lock:
        for provider in config_data.get("providers", []):
            if not isinstance(provider, dict):
                continue
            oauth_connected = oauth_provider_connected(provider) if provider.get("oauth") else False
            api_mode = provider.get("api_mode", "openai_chat_completions")
            oauth_error = str(provider.get("oauth_error") or "")
            if provider.get("oauth") and api_mode == "codex_responses":
                latest_expired_error = latest_provider_token_expired_error(str(provider.get("name", "")))
                if latest_expired_error:
                    oauth_connected = False
                    oauth_error = latest_expired_error
            providers_list.append(
                {
                    "name": provider.get("name", ""),
                    "url": provider.get("url", ""),
                    "api_key": provider.get("api_key", ""),
                    "description": provider.get("description", ""),
                    "models": provider.get("models", []),
                    "oauth": bool(provider.get("oauth")),
                    "oauth_connected": oauth_connected,
                    "oauth_needs_reauth": bool(provider.get("oauth")) and not oauth_connected,
                    "oauth_reauth_required": bool(provider.get("oauth_reauth_required")) or bool(oauth_error),
                    "oauth_error": oauth_error,
                    "authorize_url": provider.get("authorize_url", ""),
                    "token_url": provider.get("token_url", ""),
                    "redirect_uri": provider.get("redirect_uri", ""),
                    "access_token": provider.get("access_token", ""),
                    "api_mode": api_mode,
                    "is_codex_oauth": bool(provider.get("oauth")) and api_mode == "codex_responses",
                    "expires_at": provider.get("expires_at", ""),
                }
            )
    return providers_list


def get_default_codex_provider() -> Dict[str, Any]:
    """Template for OpenAI Codex/ChatGPT OAuth tokens.

    Codex is not a normal /v1/chat/completions backend. The proxy exposes a
    chat-completions facade, but forwards Codex profiles through a Responses API
    adapter against chatgpt.com/backend-api/codex. Tokens can be pasted/imported
    into config.yml, or refreshed when refresh_token is present.
    """
    return {
        "name": "codex",
        "url": "https://chatgpt.com/backend-api/codex",
        "description": "OpenAI Codex OAuth profile (Responses adapter)",
        "models": ["gpt-5.5"],
        "api_mode": "codex_responses",
        "oauth": True,
        "client_id": os.getenv("CODEX_CLIENT_ID", "app_EMoamEEZ73f0CkXaXp7hrann"),
        "client_secret": os.getenv("CODEX_CLIENT_SECRET", ""),
        "authorize_url": "",
        "token_url": "https://auth.openai.com/oauth/token",
        "redirect_uri": "",
        "scopes": [],
    }


def find_provider(name: str) -> Optional[Dict[str, Any]]:
    with config_lock:
        for provider in config_data.get("providers", []):
            if not isinstance(provider, dict):
                continue
            if provider.get("name") == name:
                return provider
    return None


def get_models_for_provider(provider_name: str) -> List[str]:
    provider = find_provider(provider_name)
    if provider is None:
        return []
    models = provider.get("models", [])
    return [str(model) for model in models if model is not None]


def get_oauth_callback_url(request: Request, provider_name: str, provider: Dict[str, Any]) -> str:
    redirect_uri = provider.get("redirect_uri")
    if redirect_uri:
        return str(redirect_uri)
    base_url = f"{request.url.scheme}://{request.url.netloc}"
    return base_url + f"/admin/providers/{provider_name}/oauth/callback"


def codex_group_has_explicit_members(group_name: str, group: Any) -> bool:
    return (
        group_name == "codex"
        and isinstance(group, dict)
        and group.get("codex_use_configured_members") is True
    )


def get_groups() -> List[Dict[str, Any]]:
    from routing_preferences import describe
    groups_list: List[Dict[str, Any]] = []
    with config_lock:
        groups = config_data.get("groups", {})
        for group_name, group in groups.items():
            if not isinstance(group, dict):
                continue
            members = group.get("members", [])
            groups_list.append(
                {
                    "name": group_name,
                    "description": group.get("description", ""),
                    "strategy": group.get("strategy", "round_robin"),
                    "members": members if isinstance(members, list) else [],
                    "routing_preferences": describe(config_data, group_name),
                    **({"reasoning_policy": group["reasoning_policy"]} if group.get("reasoning_policy") else {}),
                    **({"codex_member_mode": "configured" if codex_group_has_explicit_members(group_name, group)
                        else "automatic"} if group_name == "codex" else {}),
                }
            )
    return groups_list


def normalize_group_members(
    member_providers: List[str],
    member_models: List[str],
    member_types: Optional[List[str]] = None,
    member_groups: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    members: List[Dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    max_len = max(len(member_providers), len(member_models), len(member_types or []), len(member_groups or []))
    for index in range(max_len):
        member_type = (member_types[index] if member_types and index < len(member_types) else "provider").strip() or "provider"
        if member_type == "group":
            group_name = (member_groups[index] if member_groups and index < len(member_groups) else "").strip()
            if not group_name:
                continue
            key = ("group", group_name, "")
            if key in seen:
                continue
            seen.add(key)
            members.append({"group": group_name})
            continue
        provider_name = (member_providers[index] if index < len(member_providers) else "").strip()
        model_name = (member_models[index] if index < len(member_models) else "").strip()
        if not provider_name or not model_name:
            continue
        key = ("provider", provider_name, model_name)
        if key in seen:
            continue
        seen.add(key)
        members.append({"provider": provider_name, "model": model_name})
    return members


def group_has_cycle(candidate_name: str, members: List[Dict[str, str]], groups: Dict[str, Any], seen: Optional[set[str]] = None) -> bool:
    seen = seen or set()
    for member in members:
        nested_name = member.get("group")
        if not nested_name:
            continue
        if nested_name == candidate_name:
            return True
        if nested_name in seen:
            continue
        seen.add(nested_name)
        nested_group = groups.get(nested_name)
        if isinstance(nested_group, dict):
            nested_members = nested_group.get("members", [])
            if isinstance(nested_members, list) and group_has_cycle(candidate_name, nested_members, groups, seen):
                return True
    return False


def save_group(
    group_name: str, description: str, strategy: str, members: List[Dict[str, str]],
    original_name: Optional[str] = None, *, reasoning_mode: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> None:
    clean_name = group_name.strip()
    if not clean_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Group name is required")
    clean_strategy = strategy.strip() or "round_robin"
    if clean_strategy not in {"round_robin", "fallback"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Strategy must be round_robin or fallback")
    if not members:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one group member is required")
    with config_lock:
        import copy
        data = copy.deepcopy(config_data)
        groups = data.setdefault("groups", {})
        if not isinstance(groups, dict):
            groups = {}
            data["groups"] = groups
        if clean_name in (data.get("transcription_groups") or {}):
            raise HTTPException(409, "Name is already used by a transcription group")
        provider_map = {provider.get("name"): provider for provider in data.get("providers", []) if isinstance(provider, dict)}
        for member in members:
            nested_group = member.get("group")
            if nested_group:
                if nested_group not in groups or not isinstance(groups.get(nested_group), dict):
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Group '{nested_group}' does not exist")
                continue
            provider_name = member.get("provider", "")
            model_name = member.get("model", "")
            if provider_name == "compute":
                from compute_catalog import CATALOG
                if model_name not in {"local/" + mid for mid in CATALOG}:
                    raise HTTPException(400, "Invalid catalog compute model")
                continue
            provider = provider_map.get(provider_name)
            if provider is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Provider '{provider_name}' does not exist")
            # Codex overrides this lookup with the same account-scoped catalog
            # used by the group picker, not the legacy models in config.yml.
            if model_name not in get_models_for_provider(provider_name):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Model '{model_name}' is not available on provider '{provider_name}'")
        previous = groups.get(original_name or clean_name) or {}
        try:
            policy = (previous.get("reasoning_policy") if reasoning_mode is None
                      else reasoning.normalize(reasoning_mode, reasoning_effort))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if group_has_cycle(clean_name, members, groups):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Group '{clean_name}' cannot contain itself, directly or through another group")
        if original_name and original_name != clean_name:
            if clean_name in groups:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Group '{clean_name}' already exists")
            groups.pop(original_name, None)
            from routing_preferences import move_or_remove
            move_or_remove(data, original_name, clean_name)
        elif not original_name and clean_name in groups:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Group '{clean_name}' already exists")
        groups[clean_name] = {
            "description": description.strip(),
            "strategy": clean_strategy,
            "members": members,
        }
        if policy:
            groups[clean_name]["reasoning_policy"] = policy
        if clean_name == "codex":
            # A deliberate save opts this legacy built-in pool into explicit routing.
            groups[clean_name]["codex_use_configured_members"] = True
        save_config(data)


def delete_group(group_name: str) -> None:
    with config_lock:
        import copy
        updated = copy.deepcopy(config_data)
        groups = updated.get("groups", {})
        if not isinstance(groups, dict) or group_name not in groups:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Group '{group_name}' not found")
        groups.pop(group_name)
        from routing_preferences import move_or_remove
        move_or_remove(updated, group_name)
        save_config(updated)


async def test_group_prompt(group_name: str, prompt: str, reasoning_effort: str = "") -> Dict[str, Any]:
    from routing_preferences import for_request
    import sys
    if reasoning_effort or group_name in {"codex", "hermes-main"} or reasoning.read(sys.modules[__name__], group_name) or for_request(sys.modules[__name__], group_name) is not None:
        return await test_group_model(group_name, group_name, prompt, reasoning_effort=reasoning_effort)
    endpoints = resolve_group(group_name)
    payload = {"model": None, "messages": [{"role": "user", "content": prompt}]}
    last_error = None
    for endpoint in endpoints:
        model_name = endpoint.get("model")
        if model_name:
            payload["model"] = model_name
        headers = build_provider_headers(endpoint)
        try:
            target_url = resolve_endpoint_url(endpoint)
            async with http_client.stream("POST", target_url, json=payload, headers=headers, timeout=PROVIDER_TEST_TIMEOUT_SECONDS) as response:
                body = await response.aread()
                text = body.decode("utf-8", errors="replace")
                if response.status_code == 200:
                    try:
                        parsed = json.loads(text)
                        output = json.dumps(parsed, indent=2, ensure_ascii=False)
                    except json.JSONDecodeError:
                        output = text
                    return {
                        "success": True,
                        "provider": endpoint.get("name", "unknown"),
                        "status_code": response.status_code,
                        "response": output,
                    }
                if error_policy.ambiguous_status(response.status_code, text):
                    return {"success": False, "provider": endpoint.get("name", "unknown"),
                            "status_code": 502, "response": str(error_policy.Diagnostic("execution_uncertain", upstream_status=response.status_code))}
                if response.status_code in {429,503}:
                    last_error = f"{endpoint.get('name', 'unknown')} returned {response.status_code}"
                    continue
                return {
                    "success": False,
                    "provider": endpoint.get("name", "unknown"),
                    "status_code": response.status_code,
                    "response": text,
                }
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_error = error_policy.transport(exc)
            if error_policy.safe_connect(exc):
                continue
            return {"success": False, "provider": endpoint.get("name", "unknown"),
                    "status_code": 502, "response": str(last_error)}
        except Exception:
            return {"success": False, "provider": endpoint.get("name", "unknown"),
                    "status_code": 502, "response": str(error_policy.Diagnostic("execution_uncertain"))}
    return {
        "success": False,
        "provider": endpoints[-1].get("name", "unknown") if endpoints else "unknown",
        "status_code": 502,
        "response": last_error or "All provider endpoints failed",
    }


def parse_models_text(models_text: str) -> List[str]:
    return [part.strip() for part in models_text.replace(",", "\n").splitlines() if part.strip()]


def add_provider(name: str, base_url: str, api_key: str, description: str, models: List[str], extra: Optional[Dict[str, Any]] = None) -> None:
    normalized_models = [str(model).strip() for model in models if str(model).strip()]
    if not normalized_models:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one model is required for a provider")
    with config_lock:
        data = config_data
        providers = data.setdefault("providers", [])
        if not isinstance(providers, list):
            # Coerce invalid providers config to empty list to allow admin fixes via UI
            providers = []
            data["providers"] = providers
        if any(provider.get("name") == name for provider in providers if isinstance(provider, dict)):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Provider name '{name}' already exists")
        provider_obj = {
            "name": name,
            "url": base_url,
            "api_key": api_key,
            "description": description,
            "models": normalized_models,
        }
        if extra:
            provider_obj.update(extra)
        providers.append(provider_obj)
        save_config(data)


def ensure_group_member(group_name: str, provider_name: str, model_name: str, description: str = "", strategy: str = "round_robin") -> None:
    """Ensure a provider/model pair is exposed through a model group.

    This keeps the admin Codex helper safe to click repeatedly: it creates the
    gpt-5.5 pool when missing and avoids duplicate member rows when a profile is
    edited or re-imported.
    """
    with config_lock:
        data = config_data
        groups = data.setdefault("groups", {})
        if not isinstance(groups, dict):
            groups = {}
            data["groups"] = groups
        group = groups.setdefault(group_name, {"description": description, "strategy": strategy, "members": []})
        if codex_group_has_explicit_members(group_name, group):
            return
        if not isinstance(group, dict):
            group = {"description": description, "strategy": strategy, "members": []}
            groups[group_name] = group
        group.setdefault("description", description)
        group.setdefault("strategy", strategy)
        members = group.setdefault("members", [])
        if not isinstance(members, list):
            members = []
            group["members"] = members
        exists = any(isinstance(member, dict) and member.get("provider") == provider_name and member.get("model") == model_name for member in members)
        if not exists:
            members.append({"provider": provider_name, "model": model_name})
        save_config(data)


def upsert_codex_profile(name: str, access_token: str = "", refresh_token: str = "", description: str = "") -> None:
    base_provider = get_default_codex_provider()
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Codex profile name is required")
    clean_access_token = access_token.strip()
    clean_refresh_token = refresh_token.strip()
    clean_description = description.strip() or base_provider["description"]
    existing = find_provider(clean_name)
    if existing is None:
        add_provider(
            name=clean_name,
            base_url=base_provider["url"],
            api_key=clean_access_token,
            description=clean_description,
            models=base_provider["models"],
            extra={
                "api_mode": base_provider["api_mode"],
                "oauth": base_provider["oauth"],
                "client_id": base_provider["client_id"],
                "client_secret": base_provider["client_secret"],
                "authorize_url": base_provider["authorize_url"],
                "token_url": base_provider["token_url"],
                "redirect_uri": base_provider["redirect_uri"],
                "scopes": base_provider["scopes"],
                "access_token": clean_access_token,
                "refresh_token": clean_refresh_token,
                "expires_at": "",
                "oauth_reauth_required": False,
                "oauth_error": "",
            },
        )
    else:
        with config_lock:
            existing["url"] = existing.get("url") or base_provider["url"]
            existing["description"] = clean_description
            existing["models"] = base_provider["models"]
            existing["api_mode"] = base_provider["api_mode"]
            existing["oauth"] = base_provider["oauth"]
            existing["client_id"] = existing.get("client_id") or base_provider["client_id"]
            existing["client_secret"] = existing.get("client_secret") or base_provider["client_secret"]
            existing["authorize_url"] = existing.get("authorize_url") or base_provider["authorize_url"]
            existing["token_url"] = existing.get("token_url") or base_provider["token_url"]
            existing["redirect_uri"] = existing.get("redirect_uri") or base_provider["redirect_uri"]
            existing["scopes"] = existing.get("scopes") or base_provider["scopes"]
            existing["access_token"] = clean_access_token
            existing["api_key"] = clean_access_token
            if clean_refresh_token:
                existing["refresh_token"] = clean_refresh_token
            existing["expires_at"] = ""
            existing.pop("oauth_reauth_required", None)
            existing.pop("oauth_error", None)
            save_config(config_data)
    ensure_group_member(
        "gpt-5.5",
        clean_name,
        "gpt-5.5",
        description="Balanced Codex pool for Hermes/OpenAI-compatible clients",
        strategy="round_robin",
    )


def add_codex_profile(name: str, access_token: str = "", refresh_token: str = "", description: str = "") -> None:
    if find_provider(name.strip()) is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Provider '{name.strip()}' already exists")
    upsert_codex_profile(name=name, access_token=access_token, refresh_token=refresh_token, description=description)


def delete_provider(name: str) -> None:
    with config_lock:
        data = config_data
        providers = data.get("providers", [])
        if not isinstance(providers, list):
            # Coerce invalid providers config to empty list to allow admin fixes via UI
            providers = []
            data["providers"] = providers
        before = len(providers)
        providers = [provider for provider in providers if provider.get("name") != name]
        if len(providers) == before:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{name}' not found")
        data["providers"] = providers
        groups = data.get("groups", {})
        if isinstance(groups, dict):
            for group in groups.values():
                if not isinstance(group, dict):
                    continue
                members = group.get("members", [])
                if isinstance(members, list):
                    group["members"] = [member for member in members if member.get("provider") != name]
        save_config(data)


def provider_to_endpoint(provider: Dict[str, Any], model_name: Optional[str] = None) -> Dict[str, Any]:
    resolved_model = model_name or (provider.get("models", [None])[0] if provider.get("models") else None)
    all_metadata = provider.get("model_metadata") if isinstance(provider.get("model_metadata"), dict) else {}
    model_metadata = all_metadata.get(str(resolved_model), {}) if resolved_model is not None else {}
    if not isinstance(model_metadata, dict):
        model_metadata = {}
    return {
        "name": provider.get("name", ""),
        "url": provider.get("url", ""),
        "api_key": provider.get("api_key", ""),
        "description": provider.get("description", ""),
        "oauth": provider.get("oauth", False),
        "api_mode": provider.get("api_mode", "openai_chat_completions"),
        "access_token": provider.get("access_token", ""),
        "refresh_token": provider.get("refresh_token", ""),
        "token_url": provider.get("token_url", ""),
        "client_id": provider.get("client_id", ""),
        "client_secret": provider.get("client_secret", ""),
        "expires_at": provider.get("expires_at", ""),
        "oauth_reauth_required": provider.get("oauth_reauth_required", False),
        "oauth_error": provider.get("oauth_error", ""),
        "model": resolved_model,
        "model_metadata": model_metadata,
    }


def resolve_group(group_name: str, seen: Optional[set[str]] = None) -> List[Dict[str, Any]]:
    seen = seen or set()
    if group_name in seen:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Group nesting cycle detected at '{group_name}'")
    seen.add(group_name)
    with config_lock:
        groups = config_data.get("groups", {})
        group = groups.get(group_name)
        if not group or not isinstance(group, dict):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Model group '{group_name}' not configured")
        members = group.get("members", [])
        if not isinstance(members, list):
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Invalid members configured for group '{group_name}'")
        if not members:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"No members configured for group '{group_name}'")
        provider_map = {provider.get("name"): provider for provider in config_data.get("providers", []) if isinstance(provider, dict)}
        endpoints: List[Dict[str, Any]] = []
        for member in members:
            if not isinstance(member, dict):
                continue
            nested_group = member.get("group")
            if nested_group:
                endpoints.extend(resolve_group(str(nested_group), set(seen)))
                continue
            provider_name = member.get("provider")
            model_name = member.get("model")
            if not provider_name:
                continue
            if provider_name == "compute":
                # Synthetic compute provider, resolved from currently healthy nodes.
                from compute_plane import endpoints as compute_endpoints
                endpoints.extend(compute_endpoints(str(model_name or "")))
                continue
            provider = provider_map.get(provider_name)
            if not provider:
                continue
            endpoints.append(provider_to_endpoint(provider, str(model_name) if model_name else None))
    if not endpoints:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"No endpoints configured for group '{group_name}'")
    return route_endpoints(group_name, endpoints)


def resolve_requested_model(model_name: str) -> List[Dict[str, Any]]:
    """Resolve an OpenAI model name to provider endpoints.

    Explicit groups still work for aliases/pools, but direct provider model names
    are also routable. If multiple providers expose the same real model name,
    they are treated as a round-robin pool under that model name.
    """
    try:
        return resolve_group(model_name)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
    with config_lock:
        endpoints: List[Dict[str, Any]] = []
        for provider in config_data.get("providers", []):
            if not isinstance(provider, dict):
                continue
            models = [str(model) for model in provider.get("models", []) if model is not None]
            if model_name not in models:
                continue
            endpoints.append(provider_to_endpoint(provider, model_name))
    from compute_plane import endpoints as compute_endpoints
    endpoints.extend(compute_endpoints(model_name))
    if not endpoints:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Model '{model_name}' not configured")
    return route_endpoints(model_name, endpoints)


def build_playground_messages(prompt: str, image_data_url: str = "", history=None) -> List[Dict[str, Any]]:
    if image_data_url:
        content: Any = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ]
    else:
        content = prompt
    return list(history or []) + [{"role": "user", "content": content}]


def extract_chat_message_text(response_text: str) -> str:
    try:
        data = json.loads(response_text)
    except Exception:
        return response_text
    text = extract_output_from_chat_payload(data)
    return text if text else response_text


def playground_visible_answer(response_text: str) -> str:
    """For admin chat, never turn protocol reasoning into final answer/history."""
    try:
        data = json.loads(response_text)
    except (ValueError, TypeError):
        if not any(line.startswith(("event:", "data:")) for line in response_text.splitlines()):
            return response_text
        final = []
        for line in response_text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "response.output_text.delta" and isinstance(event.get("delta"), str):
                final.append(event["delta"])
            elif isinstance(event.get("choices"), list):
                text = extract_log_output_from_chat_payload(event)
                if text:
                    final.append(text)
        return "".join(final)
    if not isinstance(data, dict):
        return response_text
    if isinstance(data.get("choices"), list):
        return extract_log_output_from_chat_payload(data)
    if isinstance(data.get("output"), list):
        return "".join(_log_text_from_content(item.get("content")) for item in data["output"]
                       if isinstance(item, dict) and item.get("type") == "message")
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    return ""


def build_curl_command(target_url: str, payload: Dict[str, Any], has_auth: bool, bearer_placeholder: str = "API_KEY") -> str:
    payload_text = json.dumps(payload, ensure_ascii=False, indent=2)
    curl_flags = "-N -sS" if payload.get("stream") is True else "-sS"
    lines = [
        f"curl {curl_flags} {json.dumps(target_url)} \\",
        "  -H 'Content-Type: application/json' \\",
    ]
    if has_auth:
        lines.append("  -H 'Authorization: " + "Bearer " + bearer_placeholder + "' \\")
    lines.append("  -d @- <<'JSON'")
    return "\n".join(lines) + "\n" + payload_text + "\nJSON"


def build_aiproxy_chat_completions_url(request: Request) -> str:
    configured_base_url = os.getenv("AIPROXY_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured_base_url:
        return f"{configured_base_url}/v1/chat/completions"

    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
    forwarded_host = request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
    forwarded_prefix = request.headers.get("x-forwarded-prefix", "").split(",", 1)[0].strip().rstrip("/")

    scheme = forwarded_proto or request.url.scheme
    host = forwarded_host or request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}{forwarded_prefix}/v1/chat/completions"


async def image_upload_to_data_url(image: Optional[UploadFile]) -> tuple[str, str]:
    if image is None or not image.filename:
        return "", ""
    content_type = image.content_type or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Attached file must be an image")
    data = await image.read()
    if not data:
        return "", ""
    max_bytes = 8 * 1024 * 1024
    if len(data) > max_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Image is too large for playground upload (max 8 MiB)")
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{content_type};base64,{encoded}", image.filename


def parse_playground_target(target: str) -> tuple[str, str]:
    if ":" in target:
        target_type, target_name = target.split(":", 1)
        target_type = target_type.strip()
        target_name = target_name.strip()
        if target_type in {"provider", "group", "compute"} and target_name:
            return target_type, target_name
    return "provider", target.strip()


def playground_target_value(target_type: str, target_name: str) -> str:
    return f"{target_type}:{target_name}"


def compute_playground_models() -> List[str]:
    """Only models with a connected, verified, approved compute node."""
    from compute_catalog import CATALOG
    from compute_plane import endpoints as compute_endpoints
    available = [f"local/{mid}" for mid in CATALOG
                 if compute_endpoints(f"local/{mid}")]
    return available + (["local/auto"] if available else [])


def playground_reasoning_fields(effort: str = "", *, compute: bool = False) -> Dict[str, Any]:
    """Translate a test selection without claiming levels unsupported by workers."""
    if compute:
        if effort not in ("", "none", "on"):
            raise HTTPException(422, "Local compute supports thinking on/off, not effort levels")
        return {"think": effort == "on"}
    if not effort:
        return {}
    if not reasoning.clean(effort):
        raise HTTPException(422, "Invalid reasoning effort")
    return {"reasoning_effort": effort}


def playground_output_caps() -> Dict[str, int]:
    from compute_catalog import CATALOG
    caps = {f"local/{mid}": min(8192, int(item["ctx"]) - 1) for mid, item in CATALOG.items()}
    active_caps = [caps[m] for m in compute_playground_models() if m in caps]
    caps["local/auto"] = min(active_caps, default=4095)
    return caps


def playground_output_tokens(model: str, raw: str = "") -> int:
    """Bound a local Playground generation to its catalog context.

    The worker remains responsible for tokenizing the actual prompt and enforcing
    its context window. No API or worker policy is changed by this UI control.
    """
    from compute_catalog import CATALOG
    if model == "local/auto":
        contexts = [CATALOG[m.removeprefix("local/")]["ctx"]
                    for m in compute_playground_models()
                    if m.removeprefix("local/") in CATALOG]
        context = min(contexts, default=4096)
    else:
        context = CATALOG.get(model.removeprefix("local/"), {}).get("ctx", 4096)
    maximum = min(8192, int(context) - 1)
    if not raw:
        return min(1024, maximum)
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,5}", raw):
        raise HTTPException(422, "Maximum output tokens must be a whole number")
    value = int(raw)
    if not 1 <= value <= maximum:
        raise HTTPException(422, f"Maximum output tokens must be between 1 and {maximum}")
    return value


def build_playground_curl_for_target(target: str, model_name: str, prompt: str, image_data_url: str = "", proxy_url: str = "/v1/chat/completions", visibility: str = "private", reasoning_effort: str = "", history=None, output_tokens: str = "", stream: bool = True) -> str:
    target_type, target_name = parse_playground_target(target)
    if target_type == "compute":
        if target_name != "local" or model_name not in compute_playground_models():
            raise HTTPException(status_code=404, detail="Compute model is not ready on a connected worker")
        if image_data_url:
            raise HTTPException(status_code=400, detail="CPU compute models in this catalog do not support images")
        payload = {"model": model_name, "stream": stream, **playground_reasoning_fields(reasoning_effort, compute=True), "max_tokens": playground_output_tokens(model_name, output_tokens),
                   "messages": build_playground_messages(prompt, history=history)}
        if visibility == "public":
            payload["aiproxy_visibility"] = "public"
        return build_curl_command(proxy_url, payload, True)
    if target_type == "group":
        groups = {group["name"]: group for group in get_groups()}
        if target_name not in groups:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Model group '{target_name}' not found")
        if model_name != target_name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Group playground model must be '{target_name}'")
        payload_model = target_name
    else:
        provider = find_provider(target_name)
        if provider is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{target_name}' not found")
        if not model_name or model_name not in get_models_for_provider(target_name):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Model '{model_name}' is not configured for provider '{target_name}'")
        payload_model = model_name
    payload = {"model": payload_model, "messages": build_playground_messages(prompt, image_data_url, history), "stream": stream,
               **playground_reasoning_fields(reasoning_effort)}
    return build_curl_command(proxy_url, payload, True)


def set_playground_job(job_id: str, updates: Dict[str, Any]) -> None:
    with playground_jobs_lock:
        job = playground_jobs.setdefault(job_id, {})
        job.update(updates)
        job["updated_at"] = datetime.utcnow().isoformat()


def get_playground_job(job_id: str) -> Optional[Dict[str, Any]]:
    with playground_jobs_lock:
        job = playground_jobs.get(job_id)
        return dict(job) if job else None


def prune_playground_jobs(max_age_seconds: int = 3600) -> None:
    cutoff = time.time() - max_age_seconds
    with playground_jobs_lock:
        for job_id, job in list(playground_jobs.items()):
            if float(job.get("created_ts", 0)) < cutoff:
                playground_jobs.pop(job_id, None)


async def run_playground_job(job_id: str, target: str, model: str, prompt: str, image_data_url: str, visibility: str = "private", reasoning_effort: str = "", history=None, output_tokens: str = "") -> None:
    try:
        response = await test_playground_target(target, model, prompt, image_data_url=image_data_url, visibility=visibility, reasoning_effort=reasoning_effort, **({"history": history} if history else {}), **({"output_tokens": output_tokens} if output_tokens else {}))
        set_playground_job(job_id, {
            "status": "done",
            "success": bool(response.get("success")),
            "result": response.get("response"),
            "assistant_text": response.get("assistant_text", response.get("response")),
            "status_code": response.get("status_code"),
            "provider": response.get("provider"),
            "target": target,
            "target_type": response.get("target_type"),
            "sent_reasoning_effort": response.get("sent_reasoning_effort"),
            "reasoning_tokens": response.get("reasoning_tokens"),
            "error": None if response.get("success") else response.get("response"),
        })
    except Exception as exc:
        status_code = exc.status_code if isinstance(exc, HTTPException) else 500
        message = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        set_playground_job(job_id, {
            "status": "error",
            "success": False,
            "result": message,
            "assistant_text": message,
            "status_code": status_code,
            "target": target,
            "error": message,
        })


async def test_playground_target(target: str, model_name: str, prompt: str, image_data_url: str = "", visibility: str = "private", reasoning_effort: str = "", history=None, output_tokens: str = "") -> Dict[str, Any]:
    target_type, target_name = parse_playground_target(target)
    fields = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
    if history:
        fields["history"] = history
    if target_type == "compute":
        return await test_compute_playground_model(target_name, model_name, prompt, image_data_url, visibility, **fields, **({"output_tokens": output_tokens} if output_tokens else {}))
    if target_type == "group":
        return await test_group_model(target_name, model_name, prompt, image_data_url=image_data_url, **fields)
    return await test_provider_model(target_name, model_name, prompt, image_data_url=image_data_url, **fields)


async def test_compute_playground_model(target: str, model: str, prompt: str,
                                        image: str = "", visibility: str = "private", reasoning_effort: str = "", history=None, output_tokens: str = "") -> Dict[str, Any]:
    """Use existing WSS compute plane; never bypass per-node trust checks."""
    if target != "local" or model not in compute_playground_models():
        raise HTTPException(404, "Compute model is not ready on a connected worker")
    if image:
        raise HTTPException(400, "CPU compute models in this catalog do not support images")
    if visibility not in ("private", "public"):
        raise HTTPException(400, "Invalid compute prompt visibility")
    from compute_plane import endpoints as compute_endpoints, automatic_endpoints, forward, ComputeInferenceError
    from compute_scheduler import order_candidates

    payload = {"model": model, "stream": False, **playground_reasoning_fields(reasoning_effort, compute=True), "max_tokens": playground_output_tokens(model, output_tokens),
               "messages": build_playground_messages(prompt, history=history)}
    if visibility == "public":
        payload["aiproxy_visibility"] = "public"
    candidates = (automatic_endpoints(payload) if model == "local/auto"
                  else compute_endpoints(model))
    candidates = order_candidates(candidates, payload)
    if visibility == "private":
        candidates = [node for node in candidates if node.get("allow_private")]
    if not candidates:
        raise HTTPException(403, "No trusted compute node for private prompts. "
                                "For non-sensitive test prompts, tick the Public prompt option.")
    failures = []
    for node in candidates:
        try:
            response = await forward(node, dict(payload))
            output = response.body.decode("utf-8", errors="replace")
            result = playground_visible_answer(output)
            return {"success": True, "provider": node["name"],
                    "status_code": response.status_code, "response": output,
                    "assistant_text": result, "target_type": "compute"}
        except ComputeInferenceError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except HTTPException as exc:
            failures.append(str(exc.detail))
            if exc.status_code not in (502, 503, 504):
                raise
    raise HTTPException(503, "Compute workers unavailable: " + "; ".join(failures[-3:]))


async def test_provider_model(provider_name: str, model_name: str, prompt: str, image_data_url: str = "", reasoning_effort: str = "", history=None) -> Dict[str, Any]:
    from quota_manager import UsageReader
    provider = find_provider(provider_name)
    fields = playground_reasoning_fields(reasoning_effort)
    payload = {"model": model_name, "messages": build_playground_messages(prompt, image_data_url, history), **fields}
    request_id = uuid.uuid4().hex
    usage = UsageReader()
    sent_effort = None
    dispatched = False
    prompt_text = truncate_text(prompt + ("\n[image attached]" if image_data_url else ""))
    started_monotonic = time.monotonic()
    started_at = datetime.utcnow().isoformat()

    def finish_log(status_code: int, provider_model: str, output: Optional[str] = None, error: Optional[str] = None, first_response_at: Optional[str] = None) -> None:
        ended_at = datetime.utcnow().isoformat()
        first_ms: Optional[float] = None
        if first_response_at:
            try:
                first_ms = (datetime.fromisoformat(first_response_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000
            except Exception:
                first_ms = None
        total_ms = (time.monotonic() - started_monotonic) * 1000
        try:
            observed = usage.finish() or {}
            insert_provider_attempt(
                request_id, 1, model_name, provider_name, provider_model, status_code,
                ("success" if status_code == 200 and not error else "returned_error") if dispatched else "preflight_skip",
                error, started_at, ended_at, total_ms,
                requested_reasoning_effort=reasoning_effort or None, sent_reasoning_effort=sent_effort,
                reasoning_tokens=observed.get("reasoning_tokens"),
                **({"reported_usage": observed} if observed else {}),
            )
            insert_log(
                None,
                "Admin Playground",
                model_name,
                "admin-playground",
                provider_name,
                provider_model,
                status_code,
                started_at,
                first_response_at,
                ended_at,
                first_ms,
                total_ms,
                prompt_text,
                output,
                error,
                request_id=request_id,
            )
        except Exception:
            # Playground logging must never break the admin test request itself.
            pass

    def metrics() -> Dict[str, Any]:
        return {"sent_reasoning_effort": sent_effort,
                "reasoning_tokens": (usage.finish() or {}).get("reasoning_tokens")}

    if provider is None:
        message = f"Provider '{provider_name}' not found"
        finish_log(404, model_name or "unknown", error=message)
        return {"success": False, "provider": provider_name, "status_code": 404, "response": message, "assistant_text": message}
    if provider.get("api_mode") == "openai_audio_transcriptions":
        message = "Speech-to-text providers must be tested with an audio file at /v1/audio/transcriptions."
        return {"success": False, "provider": provider_name, "status_code": 400, "response": message, "assistant_text": message}
    if not model_name or model_name not in get_models_for_provider(provider_name):
        message = f"Model '{model_name}' is not configured for provider '{provider_name}'"
        finish_log(400, model_name or "unknown", error=message)
        return {"success": False, "provider": provider_name, "status_code": 400, "response": message, "assistant_text": message}
    endpoint = provider_to_endpoint(provider, model_name)
    api_mode = str(endpoint.get("api_mode", "openai_chat_completions"))
    if api_mode in {"openai_responses", "codex_responses"}:
        target_url = resolve_responses_url(endpoint)
    else:
        target_url = resolve_endpoint_url(endpoint)
    headers = build_provider_headers(endpoint)
    curl_command = build_curl_command(target_url, payload, bool(headers.get("Authorization")))
    try:
        await ensure_provider_token(endpoint)
        dispatched = True
        sent_effort = reasoning.requested(payload)
        if api_mode in {"openai_responses", "codex_responses"}:
            response = await send_responses_adapter(endpoint, payload)
            usage.body(response.content, response.headers.get("content-type", ""))
            first_response_at = datetime.utcnow().isoformat()
            text = response.content.decode("utf-8", errors="replace")
            content_type = response.headers.get("content-type", "")
            if api_mode == "codex_responses" and response_indicates_token_expired(response.status_code, text):
                error_text = codex_reauth_message(provider_name)
                mark_provider_reauth_required(provider_name, error_text)
                finish_log(response.status_code, model_name, error=error_text, first_response_at=first_response_at)
                return {"success": False, "provider": provider_name, "status_code": response.status_code, "response": error_text, "assistant_text": error_text, "curl_command": curl_command, **metrics()}
            if response.status_code == 200 and not looks_like_html_response(text, content_type):
                try:
                    parsed = response.json()
                    output = json.dumps(parsed, indent=2, ensure_ascii=False)
                    assistant_text = playground_visible_answer(text)
                except Exception:
                    assistant_text = playground_visible_answer(text)
                    output = text
                finish_log(response.status_code, model_name, output=assistant_text, first_response_at=first_response_at)
                return {"success": True, "provider": provider_name, "status_code": response.status_code, "response": output, "assistant_text": assistant_text, "curl_command": curl_command, **metrics()}
            error_text = provider_html_error(api_mode, text) if looks_like_html_response(text, content_type) else text
            finish_log(response.status_code, model_name, error=error_text, first_response_at=first_response_at)
            return {"success": False, "provider": provider_name, "status_code": response.status_code, "response": error_text, "assistant_text": error_text, "curl_command": curl_command, **metrics()}

        async with http_client.stream("POST", target_url, json=payload, headers=headers, timeout=PROVIDER_TEST_TIMEOUT_SECONDS) as response:
            body = await response.aread()
            usage.body(body, response.headers.get("content-type", ""))
            first_response_at = datetime.utcnow().isoformat()
            text = body.decode("utf-8", errors="replace")
            content_type = response.headers.get("content-type", "")
            if api_mode == "codex_responses" and response_indicates_token_expired(response.status_code, text):
                error_text = codex_reauth_message(provider_name)
                mark_provider_reauth_required(provider_name, error_text)
                finish_log(response.status_code, model_name, error=error_text, first_response_at=first_response_at)
                return {"success": False, "provider": provider_name, "status_code": response.status_code, "response": error_text, "assistant_text": error_text, "curl_command": curl_command, **metrics()}
            if response.status_code == 200 and not looks_like_html_response(text, content_type):
                try:
                    parsed = json.loads(text)
                    output = json.dumps(parsed, indent=2, ensure_ascii=False)
                except json.JSONDecodeError:
                    output = text
                assistant_text = playground_visible_answer(text)
                finish_log(response.status_code, model_name, output=assistant_text, first_response_at=first_response_at)
                return {"success": True, "provider": provider_name, "status_code": response.status_code, "response": output, "assistant_text": assistant_text, "curl_command": curl_command, **metrics()}
            error_text = provider_html_error(api_mode, text) if looks_like_html_response(text, content_type) else text
            finish_log(response.status_code, model_name, error=error_text, first_response_at=first_response_at)
            return {"success": False, "provider": provider_name, "status_code": response.status_code, "response": error_text, "assistant_text": error_text, "curl_command": curl_command, **metrics()}
    except HTTPException as exc:
        message = str(exc.detail)
        finish_log(int(exc.status_code or 500), model_name, error=message)
        return {"success": False, "provider": provider_name, "status_code": int(exc.status_code or 500), "response": message, "assistant_text": message, "curl_command": curl_command, **metrics()}
    except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.NetworkError) as exc:
        message = str(exc)
        finish_log(502, model_name, error=message)
        return {"success": False, "provider": provider_name, "status_code": 502, "response": message, "assistant_text": message, "curl_command": curl_command, **metrics()}
    except Exception as exc:
        message = str(exc)
        finish_log(500, model_name, error=message)
        return {"success": False, "provider": provider_name, "status_code": 500, "response": message, "assistant_text": message, "curl_command": curl_command, **metrics()}


async def _test_routed_group(group_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Opted-in groups use the real API path, including WSS and privacy gates."""
    key = create_api_key("Admin group routing test")
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://simpleai-admin-internal",
                                     follow_redirects=False) as client:
            response = await asyncio.wait_for(client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer " + key},
                json={**payload, "stream": False, "aiproxy_visibility": "private",
                      "max_tokens": 256}), timeout=PROVIDER_TEST_TIMEOUT_SECONDS)
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT provider_name, " + reasoning.log_columns() +
                " FROM Logs WHERE api_key=? ORDER BY id DESC LIMIT 1", (key,)
            ).fetchone()
        output = response.text
        assistant = playground_visible_answer(output) if response.status_code == 200 else output
        return {"success": response.status_code == 200,
                "provider": row["provider_name"] if row else "group:" + group_name,
                "target_type": "group", "status_code": response.status_code,
                "response": output, "assistant_text": assistant,
                **({name: row[name] for name in reasoning.ATTEMPT_FIELDS} if row else {})}
    finally:
        with get_db_connection() as conn:
            conn.execute("DELETE FROM API_Keys WHERE key=?", (key,))


async def test_group_model(group_name: str, model_name: str, prompt: str, image_data_url: str = "", reasoning_effort: str = "", history=None) -> Dict[str, Any]:
    if model_name != group_name:
        message = f"Group playground model must be '{group_name}'"
        return {"success": False, "provider": f"group:{group_name}", "target_type": "group", "status_code": 400, "response": message, "assistant_text": message}
    payload = {"model": group_name, "messages": build_playground_messages(prompt, image_data_url, history),
               **playground_reasoning_fields(reasoning_effort)}
    from routing_preferences import for_request
    import sys
    if reasoning_effort or group_name in {"codex", "hermes-main"} or reasoning.read(sys.modules[__name__], group_name) or for_request(sys.modules[__name__], group_name) is not None:
        return await _test_routed_group(group_name, payload)
    prompt_text = truncate_text(prompt + ("\n[image attached]" if image_data_url else ""))
    started_monotonic = time.monotonic()
    started_at = datetime.utcnow().isoformat()
    try:
        endpoints = resolve_group(group_name)
    except HTTPException as exc:
        message = str(exc.detail)
        insert_log(None, "Admin Playground", group_name, group_name, f"group:{group_name}", group_name, int(exc.status_code or 500), started_at, None, datetime.utcnow().isoformat(), None, (time.monotonic() - started_monotonic) * 1000, prompt_text, None, message)
        return {"success": False, "provider": f"group:{group_name}", "target_type": "group", "status_code": int(exc.status_code or 500), "response": message, "assistant_text": message}

    last_error = ""
    for endpoint in endpoints:
        provider_name = str(endpoint.get("name") or "unknown")
        provider_model = str(endpoint.get("model") or group_name)
        endpoint_payload = dict(payload)
        endpoint_payload["model"] = provider_model
        api_mode = str(endpoint.get("api_mode", "openai_chat_completions"))
        first_response_at: Optional[str] = None

        def finish_log(status_code_value: int, output: Optional[str] = None, error: Optional[str] = None) -> None:
            ended_at = datetime.utcnow().isoformat()
            first_ms: Optional[float] = None
            if first_response_at:
                try:
                    first_ms = (datetime.fromisoformat(first_response_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000
                except Exception:
                    first_ms = None
            total_ms = (time.monotonic() - started_monotonic) * 1000
            try:
                insert_log(None, "Admin Playground", group_name, group_name, provider_name, provider_model, status_code_value, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, output, error)
            except Exception:
                pass

        try:
            await ensure_provider_token(endpoint)
            if api_mode in {"openai_responses", "codex_responses"}:
                response = await send_responses_adapter(endpoint, endpoint_payload)
                first_response_at = datetime.utcnow().isoformat()
                text = response.content.decode("utf-8", errors="replace")
                content_type = response.headers.get("content-type", "")
                if api_mode == "codex_responses" and response_indicates_token_expired(response.status_code, text):
                    error_text = codex_reauth_message(provider_name)
                    mark_provider_reauth_required(provider_name, error_text)
                    finish_log(response.status_code, error=error_text)
                    last_error = error_text
                    continue
                if response.status_code == 200 and not looks_like_html_response(text, content_type):
                    try:
                        parsed = response.json()
                        output = json.dumps(parsed, indent=2, ensure_ascii=False)
                        assistant_text = playground_visible_answer(text)
                    except Exception:
                        assistant_text = playground_visible_answer(text)
                        output = text
                    finish_log(response.status_code, output=assistant_text)
                    return {"success": True, "provider": provider_name, "target_type": "group", "status_code": response.status_code, "response": output, "assistant_text": assistant_text}
                if error_policy.ambiguous_status(response.status_code, text):
                    diagnostic = error_policy.Diagnostic("execution_uncertain", upstream_status=response.status_code)
                    finish_log(502, error=diagnostic)
                    return {"success": False, "provider": provider_name, "target_type": "group",
                            "status_code": 502, "response": str(diagnostic), "assistant_text": str(diagnostic)}
                error_text = provider_html_error(api_mode, text) if looks_like_html_response(text, content_type) else text
                finish_log(response.status_code, error=error_text)
                if response.status_code in {429,503}:
                    last_error = f"{provider_name} returned {response.status_code}: {error_text}"
                    continue
                return {"success": False, "provider": provider_name, "target_type": "group", "status_code": response.status_code, "response": error_text, "assistant_text": error_text}

            if http_client is None:
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="HTTP client is not initialized")
            target_url = resolve_endpoint_url(endpoint)
            headers = build_provider_headers(endpoint)
            async with http_client.stream("POST", target_url, json=endpoint_payload, headers=headers, timeout=PROVIDER_TEST_TIMEOUT_SECONDS) as response:
                body = await response.aread()
                first_response_at = datetime.utcnow().isoformat()
                text = body.decode("utf-8", errors="replace")
                content_type = response.headers.get("content-type", "")
                if response.status_code == 200 and not looks_like_html_response(text, content_type):
                    try:
                        parsed = json.loads(text)
                        output = json.dumps(parsed, indent=2, ensure_ascii=False)
                    except json.JSONDecodeError:
                        output = text
                    assistant_text = playground_visible_answer(text)
                    finish_log(response.status_code, output=assistant_text)
                    return {"success": True, "provider": provider_name, "target_type": "group", "status_code": response.status_code, "response": output, "assistant_text": assistant_text}
                if error_policy.ambiguous_status(response.status_code, text):
                    diagnostic = error_policy.Diagnostic("execution_uncertain", upstream_status=response.status_code)
                    finish_log(502, error=diagnostic)
                    return {"success": False, "provider": provider_name, "target_type": "group",
                            "status_code": 502, "response": str(diagnostic), "assistant_text": str(diagnostic)}
                error_text = provider_html_error(api_mode, text) if looks_like_html_response(text, content_type) else text
                finish_log(response.status_code, error=error_text)
                if response.status_code in {429,503}:
                    last_error = f"{provider_name} returned {response.status_code}: {error_text}"
                    continue
                return {"success": False, "provider": provider_name, "target_type": "group", "status_code": response.status_code, "response": error_text, "assistant_text": error_text}
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_error = error_policy.transport(exc)
            finish_log(502, error=last_error)
            if error_policy.safe_connect(exc):
                continue
            return {"success": False, "provider": provider_name, "target_type": "group",
                    "status_code": 502, "response": str(last_error), "assistant_text": str(last_error)}
        except Exception:
            last_error = error_policy.Diagnostic("execution_uncertain")
            finish_log(502, error=last_error)
            return {"success": False, "provider": provider_name, "target_type": "group",
                    "status_code": 502, "response": str(last_error), "assistant_text": str(last_error)}
    return {"success": False, "provider": f"group:{group_name}", "target_type": "group", "status_code": 502, "response": last_error or "All group endpoints failed", "assistant_text": last_error or "All group endpoints failed"}


async def test_all_provider_models(prompt: str = "Reply with OK.", reasoning_effort: str = "") -> Dict[str, Any]:
    """Run a tiny playground-style health check against every configured provider.

    Each provider is tested with its first configured model so the admin can
    quickly see which providers are usable without opening Playground one by one.
    Tests run concurrently and use the same adapter path as Admin Playground,
    including Codex Responses/OAuth handling and normal request logging.
    """
    coroutines = []
    results: List[Dict[str, Any]] = []
    for provider in get_providers():
        if provider.get("api_mode") == "openai_audio_transcriptions":
            continue  # These checks send chat prompts, not audio.
        provider_name = str(provider.get("name") or "")
        models = provider.get("models") or []
        model_name = str(models[0]) if models else ""
        if not provider_name or not model_name:
            results.append({
                "success": False,
                "provider": provider_name or "unknown",
                "model": model_name,
                "status_code": 400,
                "response": "Provider has no configured model to test.",
            })
            continue
        fields = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
        coroutines.append(test_provider_model(provider_name, model_name, prompt, **fields))

    if not results and not coroutines:
        return {"success": False, "summary": {"total": 0, "passed": 0, "failed": 0}, "results": []}

    raw_results = await asyncio.gather(*coroutines, return_exceptions=True) if coroutines else []
    for result in raw_results:
        if isinstance(result, BaseException):
            results.append({"success": False, "provider": "unknown", "status_code": 500, "response": str(result)})
        else:
            results.append(result)
    passed = sum(1 for result in results if result.get("success"))
    summary = {"total": len(results), "passed": passed, "failed": len(results) - passed}
    return {"success": summary["failed"] == 0, "summary": summary, "results": results}


async def test_provider_candidate(name: str, base_url: str, api_key: str, models_text: str, prompt: str = "Reply with OK.", reasoning_effort: str = "") -> Dict[str, Any]:
    """Test an unsaved OpenAI-compatible provider candidate from the admin form."""
    clean_name = name.strip() or "candidate-provider"
    clean_base_url = base_url.strip().rstrip("/")
    if not clean_base_url:
        return {"success": False, "provider": clean_name, "status_code": 400, "response": "Base URL is required"}
    models = parse_models_text(models_text)
    if not models:
        models = await discover_models(clean_base_url, api_key.strip())
    if not models:
        return {"success": False, "provider": clean_name, "status_code": 400, "response": "No model configured or discovered for this provider"}
    model_name = models[0]
    provider = {
        "name": clean_name,
        "url": clean_base_url,
        "api_key": api_key.strip(),
        "models": models,
        "api_mode": "openai_chat_completions",
    }
    payload = {"model": model_name, "messages": [{"role": "user", "content": prompt or "Reply with OK."}], "stream": False,
               **playground_reasoning_fields(reasoning_effort)}
    headers = build_provider_headers(provider)
    try:
        target_url = resolve_endpoint_url(provider)
        async with http_client.stream("POST", target_url, json=payload, headers=headers, timeout=PROVIDER_TEST_TIMEOUT_SECONDS) as response:
            body = await response.aread()
            text = body.decode("utf-8", errors="replace")
            preview = text[:4000]
            if response.status_code == 200:
                try:
                    parsed = json.loads(text)
                    output = json.dumps(parsed, indent=2, ensure_ascii=False)[:4000]
                except json.JSONDecodeError:
                    output = preview
                return {"success": True, "provider": clean_name, "model": model_name, "status_code": response.status_code, "response": output}
            return {"success": False, "provider": clean_name, "model": model_name, "status_code": response.status_code, "response": preview}
    except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.NetworkError) as exc:
        return {"success": False, "provider": clean_name, "model": model_name, "status_code": 502, "response": str(exc)}
    except Exception as exc:
        return {"success": False, "provider": clean_name, "model": model_name, "status_code": 500, "response": str(exc)}


def resolve_endpoint_url(endpoint: Dict[str, Any]) -> str:
    raw_url = str(endpoint.get("url", "") or "").strip()
    if not raw_url:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Endpoint URL is missing")

    parsed = urlparse(raw_url)
    if not parsed.scheme or not parsed.netloc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Endpoint URL is invalid")

    path = parsed.path or ""
    normalized_path = path.rstrip("/")
    if "chat/completions" not in normalized_path.lower():
        if normalized_path == "":
            normalized_path = "/v1/chat/completions"
        elif normalized_path.endswith("/v1") or normalized_path.endswith("/openai/v1") or normalized_path.endswith("/v1beta2") or normalized_path.endswith("/v1beta3"):
            normalized_path = normalized_path + "/chat/completions"
    new_parsed = parsed._replace(path=normalized_path)
    return urlunparse(new_parsed)


def build_provider_headers(endpoint: Dict[str, Any]) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "User-Agent": "llm-proxy/1.0",
    }
    api_key = endpoint.get("api_key") or endpoint.get("access_token")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def build_oauth_authorize_url(request: Request, provider: Dict[str, Any], state: str) -> str:
    authorize_url = str(provider.get("authorize_url", ""))
    if not authorize_url:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OAuth provider does not have authorize_url configured")
    callback = get_oauth_callback_url(request, provider.get("name", ""), provider)
    scope = provider.get("scopes")
    if isinstance(scope, list):
        scope = " ".join(str(item) for item in scope if item)
    elif scope is None:
        scope = ""
    query_params = {
        "client_id": provider.get("client_id", ""),
        "response_type": "code",
        "redirect_uri": callback,
        "state": state,
    }
    if scope:
        query_params["scope"] = scope
    query = urlencode({key: str(value) for key, value in query_params.items() if value is not None})
    return authorize_url + ("&" if "?" in authorize_url else "?") + query


async def exchange_oauth_code(request: Request, provider: Dict[str, Any], code: str) -> Dict[str, Any]:
    token_url = str(provider.get("token_url", ""))
    if not token_url:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OAuth provider does not have token_url configured")
    callback = get_oauth_callback_url(request, provider.get("name", ""), provider)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": callback,
        "client_id": provider.get("client_id", ""),
        "client_secret": provider.get("client_secret", ""),
    }
    headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
    response = await http_client.post(token_url, data=data, headers=headers, timeout=30.0)
    try:
        token_data = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Invalid token response from OAuth provider: {exc}")
    access_token = token_data.get("access_token") or token_data.get("token")
    if not access_token:
        raise HTTPException(status_code=502, detail=f"OAuth token response missing access_token: {token_data}")
    refresh_token = token_data.get("refresh_token")
    expires_in = token_data.get("expires_in")
    result = {"access_token": access_token}
    if refresh_token:
        result["refresh_token"] = refresh_token
    if expires_in is not None:
        try:
            expires_at = datetime.utcnow().timestamp() + float(expires_in)
            result["expires_at"] = datetime.utcfromtimestamp(expires_at).isoformat()
        except Exception:
            pass
    return result



def generate_pkce_pair() -> Dict[str, str]:
    verifier = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return {"code_verifier": verifier, "code_challenge": challenge}


async def request_codex_device_code(client_id: str) -> Dict[str, Any]:
    issuer = "https://auth.openai.com"
    response = await http_client.post(
        f"{issuer}/api/accounts/deviceauth/usercode",
        json={"client_id": client_id},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=30.0,
    )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Codex device-code request failed: {response.status_code} {response.text}")
    data = response.json()
    return {
        "verification_url": f"{issuer}/codex/device",
        "user_code": data.get("user_code") or data.get("usercode"),
        "device_auth_id": data.get("device_auth_id"),
        "interval": int(str(data.get("interval") or "5")),
    }


async def poll_codex_device_authorization(device_auth_id: str, user_code: str) -> Optional[Dict[str, Any]]:
    issuer = "https://auth.openai.com"
    response = await http_client.post(
        f"{issuer}/api/accounts/deviceauth/token",
        json={"device_auth_id": device_auth_id, "user_code": user_code},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=30.0,
    )
    if response.status_code in {403, 404}:
        return None
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Codex device authorization failed: {response.status_code} {response.text}")
    return response.json()


async def exchange_codex_device_code(client_id: str, authorization_code: str, code_verifier: str) -> Dict[str, Any]:
    issuer = "https://auth.openai.com"
    redirect_uri = f"{issuer}/deviceauth/callback"
    response = await http_client.post(
        f"{issuer}/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": authorization_code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": code_verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        timeout=30.0,
    )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Codex token exchange failed: {response.status_code} {response.text}")
    token_data = response.json()
    if not token_data.get("access_token"):
        raise HTTPException(status_code=502, detail="Codex token exchange did not return access_token")
    return token_data

def parse_expires_at(value: Any) -> Optional[float]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def provider_token_expiring(provider: Dict[str, Any], skew_seconds: int = 60) -> bool:
    expires_at = parse_expires_at(provider.get("expires_at"))
    return expires_at is not None and expires_at <= time.time() + skew_seconds


def mark_provider_reauth_required(provider_name: str, reason: str) -> None:
    with config_lock:
        live_provider = find_provider(provider_name)
        if live_provider is None:
            return
        live_provider["oauth_reauth_required"] = True
        live_provider["oauth_error"] = truncate_text(reason, 500)
        save_config(config_data)


def clear_provider_reauth_required(provider_name: str) -> None:
    with config_lock:
        live_provider = find_provider(provider_name)
        if live_provider is None:
            return
        live_provider.pop("oauth_reauth_required", None)
        live_provider.pop("oauth_error", None)
        save_config(config_data)


def response_indicates_token_expired(status_code: int, text: str) -> bool:
    lower = (text or "").lower()
    return status_code == 401 and ("token_expired" in lower or "authentication token is expired" in lower or "signing in again" in lower)


def codex_reauth_message(provider_name: str) -> str:
    return f"Codex OAuth token for provider '{provider_name}' is expired. Click Reauthenticate for this provider on /admin/providers, finish device login, then try again."


async def refresh_provider_token(provider_name: str, provider: Dict[str, Any]) -> None:
    refresh_token = provider.get("refresh_token")
    token_url = provider.get("token_url")
    client_id = provider.get("client_id")
    if not refresh_token or not token_url or not client_id:
        return
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id}
    if provider.get("client_secret"):
        data["client_secret"] = provider.get("client_secret")
    response = await http_client.post(str(token_url), data=data, headers={"Accept": "application/json"}, timeout=30.0)
    if response.status_code >= 400:
        reason = f"Token refresh failed for {provider_name}: {response.text}"
        mark_provider_reauth_required(provider_name, reason)
        provider["oauth_reauth_required"] = True
        provider["oauth_error"] = reason
        raise HTTPException(status_code=502, detail=reason)
    token_data = response.json()
    access_token = token_data.get("access_token") or token_data.get("token")
    if not access_token:
        raise HTTPException(status_code=502, detail=f"Token refresh response for {provider_name} did not include access_token")
    with config_lock:
        live_provider = find_provider(provider_name)
        if live_provider is None:
            return
        live_provider["access_token"] = access_token
        live_provider["api_key"] = access_token
        provider["access_token"] = access_token
        provider["api_key"] = access_token
        if token_data.get("refresh_token"):
            live_provider["refresh_token"] = token_data["refresh_token"]
            provider["refresh_token"] = token_data["refresh_token"]
        if token_data.get("expires_in") is not None:
            expires_at = datetime.utcnow() + timedelta(seconds=float(token_data["expires_in"]))
            live_provider["expires_at"] = expires_at.isoformat()
            provider["expires_at"] = live_provider["expires_at"]
        live_provider.pop("oauth_reauth_required", None)
        live_provider.pop("oauth_error", None)
        provider.pop("oauth_reauth_required", None)
        provider.pop("oauth_error", None)
        save_config(config_data)


async def ensure_provider_token(endpoint: Dict[str, Any]) -> None:
    if endpoint.get("oauth") and provider_token_expiring(endpoint):
        await refresh_provider_token(str(endpoint.get("name", "")), endpoint)


def route_endpoints(group_name: str, endpoints: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    with config_lock:
        strategy = str(config_data.get("groups", {}).get(group_name, {}).get("strategy", "round_robin"))
    if strategy != "round_robin" or len(endpoints) <= 1:
        return endpoints
    with route_counters_lock:
        index = route_counters.get(group_name, 0) % len(endpoints)
        route_counters[group_name] = route_counters.get(group_name, 0) + 1
    return endpoints[index:] + endpoints[:index]


def resolve_responses_url(endpoint: Dict[str, Any]) -> str:
    raw_url = str(endpoint.get("url", "") or "").strip().rstrip("/")
    if not raw_url:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Endpoint URL is missing")
    parsed = urlparse(raw_url)
    if not parsed.scheme or not parsed.netloc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Endpoint URL is invalid")
    path = (parsed.path or "").rstrip("/")
    if not path.endswith("/responses"):
        path += "/responses"
    return urlunparse(parsed._replace(path=path))


def extract_response_text_from_sse(body: bytes | str) -> str:
    text_body = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    texts: List[str] = []
    current_event = ""
    for line in text_body.splitlines():
        line = line.strip()
        if line.startswith("event:"):
            current_event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            if not line:
                current_event = ""
            continue
        data_text = line[5:].strip()
        if not data_text or data_text == "[DONE]":
            continue
        try:
            data = json.loads(data_text)
        except Exception:
            continue
        if isinstance(data, dict):
            event_type = str(data.get("type") or current_event or "")
            # Responses streams often send both incremental delta events and final
            # completed/snapshot events. Only append top-level text fields for
            # delta events; otherwise the final event duplicates the whole answer.
            is_delta_event = "delta" in event_type
            if is_delta_event:
                value = data.get("delta")
                if not isinstance(value, str):
                    value = data.get("text")
                if not isinstance(value, str):
                    value = data.get("output_text")
                if isinstance(value, str):
                    texts.append(value)
                    continue
            if isinstance(data.get("choices"), list):
                for choice in data["choices"]:
                    delta = choice.get("delta", {}) if isinstance(choice, dict) else {}
                    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                        texts.append(delta["content"])
            elif not event_type and isinstance(data.get("content"), list):
                for content in data["content"]:
                    if isinstance(content, dict) and isinstance(content.get("text"), str):
                        texts.append(content["text"])
    return "".join(texts)


def extract_response_text(data: Any) -> str:
    if not isinstance(data, dict):
        return str(data)
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    texts: List[str] = []
    for item in data.get("output", []) if isinstance(data.get("output"), list) else []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []) if isinstance(item.get("content"), list) else []:
            if isinstance(content, dict):
                text = content.get("text") or content.get("value")
                if text:
                    texts.append(str(text))
    if texts:
        return "".join(texts)
    if isinstance(data.get("choices"), list) and data["choices"]:
        choice = data["choices"][0]
        msg = choice.get("message", {}) if isinstance(choice, dict) else {}
        if isinstance(msg, dict) and msg.get("content"):
            return str(msg["content"])
    return json.dumps(data, ensure_ascii=False)


def looks_like_html_response(text: str, content_type: str = "") -> bool:
    lower_type = (content_type or "").lower()
    stripped = (text or "").lstrip().lower()
    return "text/html" in lower_type or stripped.startswith("<html") or stripped.startswith("<!doctype html")


def looks_like_cloudflare_challenge(text: str) -> bool:
    lower = (text or "").lower()
    return "_cf_chl_opt" in lower or "challenge-platform" in lower or "enable javascript and cookies to continue" in lower


def codex_html_auth_error(text: str = "") -> str:
    if looks_like_cloudflare_challenge(text):
        return "Codex OAuth request was blocked by a ChatGPT/Cloudflare browser challenge instead of returning JSON/SSE. Reauthenticate this provider on /admin/providers; if it still happens, ChatGPT is blocking server-side Codex requests from this deployment/IP."
    return "Codex OAuth returned an HTML login/refresh page instead of JSON/SSE. Click Reauthenticate for this provider on /admin/providers, then try again."


def provider_html_error(api_mode: str, text: str = "") -> str:
    if api_mode == "codex_responses":
        return codex_html_auth_error(text)
    if looks_like_cloudflare_challenge(text):
        return "Provider returned a Cloudflare/browser challenge HTML page instead of an OpenAI-compatible JSON response."
    return "Provider returned HTML instead of an OpenAI-compatible JSON response."


def chat_completion_from_text(model: str, text: str) -> Dict[str, Any]:
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


def sse_chat_chunks(model: str, text: str):
    chunk_id = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    first = {"id": chunk_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
    yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n".encode("utf-8")
    body = {"id": chunk_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
    yield f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode("utf-8")
    end = {"id": chunk_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    yield f"data: {json.dumps(end, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


def chat_to_responses_payload(payload: Dict[str, Any], model: str) -> Dict[str, Any]:
    messages = payload.get("messages", [])
    input_messages = []
    instructions: Optional[str] = None
    if payload.get("instructions"):
        instructions = str(payload.get("instructions"))
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        role = message.get("role", "user")
        content = message.get("content", "")
        if role == "system":
            instructions = (instructions + "\n" if instructions else "") + str(content)
            continue
        input_messages.append({"role": role, "content": content})
    converted: Dict[str, Any] = {"model": model, "input": input_messages or str(payload.get("prompt", ""))}
    converted["instructions"] = instructions or "You are a helpful assistant."
    # Codex/ChatGPT Responses requires explicit non-storage. Default to false so
    # OpenAI-compatible callers do not need to know about the Responses API quirk.
    converted["store"] = bool(payload.get("store")) if payload.get("store") is not None else False
    converted["stream"] = True
    if payload.get("temperature") is not None:
        converted["temperature"] = payload.get("temperature")
    return converted


async def send_responses_adapter(endpoint: Dict[str, Any], payload: Dict[str, Any]) -> httpx.Response:
    model = str(endpoint.get("model") or payload.get("model") or "")
    converted = chat_to_responses_payload(payload, model)
    target_url = resolve_responses_url(endpoint)
    return await http_client.post(target_url, json=converted, headers=build_provider_headers(endpoint), timeout=UPSTREAM_REQUEST_TIMEOUT_SECONDS)


async def stream_provider_response(response: httpx.Response):
    async for chunk in response.aiter_bytes():
        if chunk:
            yield chunk


def get_model_profiles() -> Dict[str, Dict[str, Any]]:
    with config_lock:
        profiles = config_data.get("model_profiles", {})
        if isinstance(profiles, dict):
            return {str(name): dict(profile) for name, profile in profiles.items() if isinstance(profile, dict)}
    return {}


def get_model_profile(name: str) -> Optional[Dict[str, Any]]:
    return get_model_profiles().get(name)


def public_job(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": job["id"],
        "object": "background.job",
        "model_profile": job["model_profile"],
        "worker_type": job["worker_type"],
        "status": job["status"],
        "attempt_count": job["attempt_count"],
        "max_attempts": job["max_attempts"],
        "lease_expires_at": job.get("lease_expires_at"),
        "worker_id": job.get("worker_id"),
        "last_error": job.get("last_error"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
    }


def create_background_chat_job(payload: Dict[str, Any]) -> Dict[str, Any]:
    model_profile_name = str(payload.get("model") or "").strip()
    profile = get_model_profile(model_profile_name)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Background model profile '{model_profile_name}' not found")
    worker_type = str(profile.get("worker_type") or "")
    max_attempts = int(profile.get("max_attempts") or 1)
    job_payload = dict(payload)
    job_payload.pop("background", None)
    params = {key: value for key, value in job_payload.items() if key not in {"messages"}}
    try:
        return background_jobs.create_job(
            DB_PATH,
            model_profile=model_profile_name,
            worker_type=worker_type,
            request_payload=job_payload,
            params=params,
            max_attempts=max_attempts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def execute_background_job_once(worker_id: str = "manual-worker") -> Optional[Dict[str, Any]]:
    """Lease and run one queued job. Intended for tests/CLI/sidecar hooks, not auto-started."""
    job = background_jobs.lease_next_job(DB_PATH, worker_id=worker_id)
    if not job:
        return None
    profile = get_model_profile(str(job["model_profile"])) or {}
    worker_type = str(job.get("worker_type") or "")
    if worker_type != "llamacpp_rpc_worker":
        return background_jobs.fail_or_retry_job(DB_PATH, job["id"], worker_id, f"Worker type '{worker_type}' requires an external sidecar implementation", int(profile.get("retry_delay_seconds") or 60))
    endpoint = str(profile.get("endpoint") or "").rstrip("/")
    if not endpoint:
        return background_jobs.fail_or_retry_job(DB_PATH, job["id"], worker_id, "Missing endpoint for llamacpp_rpc worker", int(profile.get("retry_delay_seconds") or 60))
    request_payload = dict(job.get("request_payload") or {})
    if profile.get("model"):
        request_payload["model"] = profile.get("model")
    target_url = resolve_endpoint_url({"url": endpoint, "model": request_payload.get("model")})
    timeout_seconds = float(profile.get("timeout_seconds") or 21600)
    try:
        if http_client is None:
            raise RuntimeError("HTTP client is not initialized")
        leased = background_jobs.heartbeat_job(DB_PATH, job["id"], worker_id, lease_seconds=int(timeout_seconds) + 60)
        if not leased or leased.get("status") != "running" or leased.get("worker_id") != worker_id:
            return leased
        if request_payload.get("stream"):
            async with http_client.stream("POST", target_url, json=request_payload, timeout=timeout_seconds) as response:
                response.raise_for_status()
                captured = bytearray()
                async for chunk in response.aiter_bytes():
                    if chunk:
                        text = chunk.decode("utf-8", errors="replace")
                        background_jobs.append_partial_output(DB_PATH, job["id"], text)
                        captured.extend(chunk)
                final_text = extract_output_from_body(bytes(captured), response.headers.get("content-type", "application/json")) or bytes(captured).decode("utf-8", errors="replace")
                return background_jobs.complete_job(DB_PATH, job["id"], worker_id, final_text)
        response = await http_client.post(target_url, json=request_payload, timeout=timeout_seconds)
        content = response.content
        if response.status_code >= 400:
            diag = error_policy.status_diagnostic(response.status_code, content) or error_policy.Diagnostic("provider_unavailable")
            return background_jobs.fail_or_retry_job(DB_PATH, job["id"], worker_id, error_policy.persist(diag),
                int(profile.get("retry_delay_seconds") or 60),
                replay_safe=response.status_code in {429,425} or (response.status_code == 503 and not error_policy.ambiguous_status(response.status_code,content)))
        final_text = extract_output_from_body(content, response.headers.get("content-type", "application/json")) or content.decode("utf-8", errors="replace")
        return background_jobs.complete_job(DB_PATH, job["id"], worker_id, final_text)
    except Exception as exc:
        diag = error_policy.transport(exc)
        return background_jobs.fail_or_retry_job(DB_PATH, job["id"], worker_id, error_policy.persist(diag),
            int(profile.get("retry_delay_seconds") or 60), replay_safe=error_policy.safe_connect(exc))


@app.get("/")
async def health_check():
    return {"status": "ok", "message": "Proxy deluje!"}

@app.get("/v1/models")
async def list_openai_models(api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    model_ids: List[str] = []
    with config_lock:
        for provider in config_data.get("providers", []):
            if not isinstance(provider, dict):
                continue
            for model in provider.get("models", []):
                model_id = str(model).strip()
                if model_id and model_id not in model_ids:
                    model_ids.append(model_id)
        groups = config_data.get("groups", {})
        if isinstance(groups, dict):
            for group_name in groups:
                if group_name not in model_ids:
                    model_ids.append(str(group_name))
        profiles = config_data.get("model_profiles", {})
        if isinstance(profiles, dict):
            for profile_name in profiles:
                if profile_name not in model_ids:
                    model_ids.append(str(profile_name))
    from compute_catalog import CATALOG
    from compute_plane import endpoints as compute_endpoints
    for compute_id in CATALOG:
        public_id = "local/" + compute_id
        if compute_endpoints(public_id) and public_id not in model_ids:
            model_ids.append(public_id)
    if any(name.startswith("local/") for name in model_ids) and "local/auto" not in model_ids:
        model_ids.append("local/auto")
    return {"object": "list", "data": [{"id": model_id, "object": "model", "created": 0, "owned_by": "simple-aiproxy"} for model_id in model_ids]}


@app.post("/jobs")
async def create_job_endpoint(payload: Dict[str, Any], api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    job = create_background_chat_job(payload)
    return public_job(job)


@app.get("/jobs/stats")
async def get_jobs_stats(api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    return background_jobs.job_stats(DB_PATH)


@app.get("/jobs/{job_id}")
async def get_job_endpoint(job_id: str, api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    job = background_jobs.get_job(DB_PATH, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return public_job(job)


@app.get("/jobs/{job_id}/logs")
async def get_job_logs(job_id: str, api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    job = background_jobs.get_job(DB_PATH, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return {"id": job_id, "status": job["status"], "partial_output": job.get("partial_output") or "", "last_error": job.get("last_error")}


@app.get("/jobs/{job_id}/result")
async def get_job_result(job_id: str, api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    job = background_jobs.get_job(DB_PATH, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job["status"] != "succeeded":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Job is {job['status']}")
    return {"id": job_id, "object": "background.job.result", "status": job["status"], "output": job.get("final_output")}


@app.post("/jobs/{job_id}/cancel")
async def cancel_job_endpoint(job_id: str, api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    job = background_jobs.cancel_job(DB_PATH, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return public_job(job)


@app.get("/workers")
async def list_workers(api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    profiles = get_model_profiles()
    return {
        "object": "list",
        "data": [
            {
                "model_profile": name,
                "worker_type": profile.get("worker_type"),
                "health_url": profile.get("health_url"),
                "timeout_seconds": profile.get("timeout_seconds"),
                "max_parallel_jobs": profile.get("max_parallel_jobs", 1),
            }
            for name, profile in profiles.items()
        ],
    }


@app.get("/models")
async def list_proxy_models(api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Dict[str, Any]:
    del api_key_record
    return {"groups": list((config_data.get("groups") or {}).keys()), "model_profiles": get_model_profiles()}


@app.get("/metrics")
async def metrics(api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Response:
    del api_key_record
    stats = background_jobs.job_stats(DB_PATH)["statuses"]
    lines = [f'aiproxy_background_jobs{{status="{status_name}"}} {count}' for status_name, count in sorted(stats.items())]
    return Response("\n".join(lines) + "\n", media_type="text/plain")


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, background_tasks: BackgroundTasks, api_key_record: sqlite3.Row = Depends(validate_api_key)) -> Response:
    del background_tasks
    payload = await request.json()
    if payload.get("background") is True:
        from routing_preferences import for_request
        import sys
        if for_request(sys.modules[__name__], str(payload.get("model") or "")) is not None:
            raise HTTPException(400, "Group routing preferences apply to chat, not background model profiles")
        job = create_background_chat_job(payload)
        return JSONResponse({
            "id": job["id"],
            "object": "background.chat.completion",
            "status": job["status"],
        })
    requested_model = str(payload.get("model") or "")
    if not requested_model:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing model in request payload")
    from compute_scheduler import order_candidates
    from compute_plane import ComputeInferenceError, ComputeQueueError, candidate_pool, _wait_timeout
    import routing_preferences as routing
    import sys
    preference = routing.for_request(sys.modules[__name__], requested_model)
    queue_budget = error_policy.queue_budget(preference, _wait_timeout(), requested_model)
    quota_retry = globals().get("codex_quota_retry_response")
    if requested_model == "local/auto":
        from compute_plane import automatic_endpoints
        try:
            candidates = automatic_endpoints(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not candidates:
            raise HTTPException(status_code=404, detail="No worker model supports the requested automatic tier")
    else:
        resolution_started_at = datetime.utcnow().isoformat()
        try:
            candidates = resolve_requested_model(requested_model)
        except HTTPException as exc:
            retry = quota_retry(requested_model, payload) if quota_retry and exc.status_code == 503 else None
            if retry is not None:
                return log_codex_quota_retry(retry, api_key_record, requested_model, resolution_started_at)
            raise
    endpoints = routing.apply(order_candidates(candidates, payload), preference)
    api_key_value = api_key_record["key"]
    api_key_name = api_key_record["name"] if "name" in api_key_record.keys() else None
    prompt_text = extract_prompt(payload)
    request_id = getattr(getattr(request, "state", None), "active_tracking_id", None) or uuid.uuid4().hex
    reasoning.observe_dispatch(request, request_id)
    import adaptive_router
    adaptive_router.observe(requested_model, endpoints, payload, request_id, preference=preference)
    requested_effort = reasoning.requested(payload)
    override_effort = reasoning.get_override(reasoning.read(sys.modules[__name__], requested_model), payload)
    sent_effort = None
    reasoning_skips = 0
    preflight_errors = []
    attempt_no = 0
    started_monotonic = time.monotonic()
    started_at = datetime.utcnow().isoformat()
    last_error: Optional[str] = None
    last_queue_error = None
    pooled_compute_indices = set()
    fallback_statuses = {401, 403, 408, 409, 413, 425, 429, 500, 502, 503, 504}
    fallback_client_error = free_pool_can_fallback_bad_request(requested_model, payload, len(endpoints))
    first_client_error: Optional[tuple[int, bytes, str, str, str, str, str]] = None
    unavailable_skip: Optional[tuple[str, str, str]] = None
    reported_retry_deadlines = []

    def timing(first_at: Optional[str] = None) -> tuple[str, Optional[float], float]:
        ended = datetime.utcnow().isoformat()
        total_ms = (time.monotonic() - started_monotonic) * 1000
        first_ms: Optional[float] = None
        if first_at:
            try:
                first_ms = (datetime.fromisoformat(first_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000
            except Exception:
                first_ms = None
        return ended, first_ms, total_ms

    def begin_attempt() -> tuple[int, str, float]:
        nonlocal attempt_no
        attempt_no += 1
        return attempt_no, datetime.utcnow().isoformat(), time.monotonic()

    import circuit_breaker as shadow
    import quota_manager as quota

    quota_ticket = None
    shadow_ticket = None
    shadow_retry_hint = None

    def shadow_finish(action, status=None, error=None, category=None):
        nonlocal shadow_ticket, quota_ticket
        qticket, quota_ticket = quota_ticket, None
        quota.observe_finish(qticket, action, status, category)
        ticket, shadow_ticket = shadow_ticket, None
        shadow.observe_finish(ticket, action, status, category, error, shadow_retry_hint)

    def record_attempt(
        number: int,
        provider_name: str,
        provider_model: str,
        status_code: Optional[int],
        action: str,
        error: Optional[str],
        attempt_started_at: str,
        attempt_started_monotonic: float,
        *,
        health_category: Optional[str] = None,
    ) -> None:
        diagnostic = error_policy.attempt_diagnostic(action, status_code, error)
        adaptive_router.outcome(request_id, provider_name, provider_model, action, status_code, health_category)
        observed = (quota_ticket.reader.finish() or {}) if quota_ticket is not None else {}
        token_count = observed.get("reasoning_tokens")
        shadow_finish(action, status_code, error, health_category)
        attempt_ended_at = datetime.utcnow().isoformat()
        attempt_total_ms = (time.monotonic() - attempt_started_monotonic) * 1000
        insert_provider_attempt(
            request_id,
            number,
            requested_model,
            provider_name,
            provider_model,
            status_code,
            action,
            diagnostic or error,
            attempt_started_at,
            attempt_ended_at,
            attempt_total_ms,
            **({"health_category": health_category} if health_category else {}),
            **({"requested_reasoning_effort": requested_effort} if requested_effort is not None else {}),
            **({"sent_reasoning_effort": sent_effort} if sent_effort is not None else {}),
            **({"reasoning_tokens": token_count} if token_count is not None else {}),
            **({"reported_usage": observed} if observed else {}),
        )

    def terminal_failure(diagnostic, status_code=502, action="uncertain_no_retry", health_category=None):
        record_attempt(number, provider_name, provider_model, status_code, action,
                       diagnostic, attempt_started_at, attempt_started_monotonic,
                       health_category=health_category)
        ended_at, first_ms, total_ms = timing()
        insert_log(api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model, status_code, started_at, None,
                        ended_at, first_ms, total_ms, prompt_text, None, diagnostic,
                        request_id=request_id)
        return JSONResponse({"detail": str(diagnostic), "error": {
            "message": str(diagnostic), **diagnostic.metadata()}},
            status_code=status_code, headers={"X-Request-ID": request_id})

    for endpoint_index, endpoint in enumerate(endpoints):
        if endpoint_index in pooled_compute_indices:
            continue
        provider_name = str(endpoint.get("name", "unknown"))
        provider_model = str(endpoint.get("model") or "")
        sent_effort = None
        reasoning.observe_dispatch(request, request_id)
        if override_effort is not None and not reasoning.supports(endpoint, override_effort):
            number, attempt_started_at, attempt_started_monotonic = begin_attempt()
            reasoning_skips += 1
            last_error = f"No eligible provider in this group supports reasoning effort '{override_effort}'"
            record_attempt(number, provider_name, provider_model, None, "reasoning_skip",
                           last_error, attempt_started_at, attempt_started_monotonic)
            continue
        provider_payload = prepare_provider_chat_payload(
            reasoning.apply(payload, override_effort) if override_effort is not None else payload, endpoint, provider_model
        )
        if endpoint.get("api_mode") == "compute_worker":
            # Validate request controls before the generic provider fallback
            # handler, so malformed think/budget fields return HTTP 400.
            from compute_plane import prepare_worker_thinking
            provider_payload = prepare_worker_thinking(provider_payload)
        # Private by default: untrusted machines must not receive prompts unless
        # the API caller explicitly marks the request public.
        if endpoint.get("api_mode") == "compute_worker" and not endpoint.get("allow_private") and payload.get("aiproxy_visibility") != "public":
            number, attempt_started_at, attempt_started_monotonic = begin_attempt()
            reason = "Compute node is not trusted for private requests"
            record_attempt(number, provider_name, provider_model, None, "privacy_skip", reason, attempt_started_at, attempt_started_monotonic)
            last_error = error_policy.Diagnostic("privacy_restricted")
            continue
        cooldown_remaining = provider_cooldown_remaining(endpoint)
        unavailable_remaining = (provider_cooldown_remaining(
            endpoint, scope=FREE_POOL_UNAVAILABLE_SCOPE
        ) if fallback_client_error else 0.0)
        cooldown_remaining = max(cooldown_remaining, unavailable_remaining)
        if cooldown_remaining > 0:
            reported = provider_cooldown_remaining(endpoint, scope=PROVIDER_REPORTED_RETRY_SCOPE)
            if reported > 0 and not unavailable_remaining:
                collect_reported_retry(reported_retry_deadlines, endpoint, cooldown_remaining)
            shadow.observe_skip(endpoint)
            number, attempt_started_at, attempt_started_monotonic = begin_attempt()
            cooldown_kind = "free-pool unavailable model" if unavailable_remaining > 0 else "provider cooldown"
            cooldown_reason = f"{cooldown_kind} active ({cooldown_remaining:.1f}s remaining)"
            if unavailable_remaining > 0:
                unavailable_skip = (provider_name, provider_model, cooldown_reason)
            record_attempt(
                number,
                provider_name,
                provider_model,
                None,
                "cooldown_skip",
                cooldown_reason,
                attempt_started_at,
                attempt_started_monotonic,
            )
            last_error = error_policy.Diagnostic("provider_cooldown")
            continue
        preflight_reason = provider_preflight_skip_reason(provider_payload, endpoint)
        if preflight_reason:
            preflight_errors.append(preflight_reason)
            number, attempt_started_at, attempt_started_monotonic = begin_attempt()
            record_attempt(
                number,
                provider_name,
                provider_model,
                None,
                "preflight_skip",
                preflight_reason,
                attempt_started_at,
                attempt_started_monotonic,
            )
            last_error = preflight_reason
            continue

        number, attempt_started_at, attempt_started_monotonic = begin_attempt()
        shadow_ticket = shadow.observe_start(endpoint)
        shadow_retry_hint = None
        compute_returned = False
        received_response = False
        dispatch_started = False
        response = None
        try:
            await ensure_provider_token(endpoint)
            api_mode = str(endpoint.get("api_mode", "openai_chat_completions"))
            if api_mode == "compute_worker":
                from compute_plane import forward_http as compute_forward, sse_has_output
                pool = candidate_pool(endpoints, endpoint_index)
                pooled_compute_indices.update(range(endpoint_index + 1, endpoint_index + len(pool)))

                def selected(worker):
                    nonlocal endpoint, provider_name, provider_model, sent_effort
                    sent_effort = reasoning.requested(provider_payload)
                    endpoint = worker
                    provider_name = str(worker.get("name", "unknown"))
                    provider_model = str(worker.get("model") or "")

                output = await compute_forward(
                    endpoint, dict(provider_payload), request_id=request_id,
                    candidates=pool, on_selected=selected,
                    disconnected=request.is_disconnected,
                    **queue_budget.options(),
                    **({"free_pool_scope": True} if fallback_client_error else {}),
                )
                compute_returned = True
                if isinstance(output, StreamingResponse):
                    original_iterator = output.body_iterator
                    async def metered_local_stream():
                        first_at = None
                        stream_outcome = "cancelled"
                        error = None
                        try:
                            async for part in original_iterator:
                                if first_at is None and sse_has_output(part):
                                    first_at = datetime.utcnow().isoformat()
                                yield part
                            if getattr(output,"compute_stream_error",None):
                                stream_outcome="interrupted"
                                error="Compute stream interrupted"
                            else:
                                stream_outcome = "completed"
                        except Exception:
                            stream_outcome = "interrupted"
                            error = "Compute stream interrupted"
                            raise
                        finally:
                            from anyio import CancelScope
                            with CancelScope(shield=True):
                                close = getattr(original_iterator, "aclose", None)
                                if close is not None:
                                    await close()
                            if stream_outcome == "cancelled":
                                error = "Compute stream cancelled"
                            action = {"completed": "success", "interrupted": "stream_error",
                                      "cancelled": "stream_cancelled"}[stream_outcome]
                            record_attempt(number, provider_name, provider_model, 200, action,
                                           error, attempt_started_at, attempt_started_monotonic)
                            ended_at, first_ms, total_ms = timing(first_at)
                            insert_log(api_key_value, api_key_name, requested_model, requested_model,
                                       provider_name, provider_model, 200, started_at, first_at, ended_at,
                                       first_ms, total_ms, prompt_text, None, error,
                                       request_id=request_id, stream_outcome=stream_outcome)
                    output.body_iterator = metered_local_stream()
                    return output
                # Keep Compute completions consistent with other providers:
                # request logs include the visible assistant text, not only
                # status and prompt. Worker response size is already bounded.
                try:
                    output_text = extract_response_text(json.loads(output.body))
                except (AttributeError, UnicodeDecodeError, ValueError, TypeError):
                    output_text = None
                record_attempt(number, provider_name, provider_model, 200, "success", None, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing(datetime.utcnow().isoformat())
                insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, 200, started_at, None, ended_at, first_ms, total_ms, prompt_text, output_text, None, request_id=request_id)
                return output
            if api_mode in {"openai_responses", "codex_responses"}:
                quota_ticket = quota.observe_start(endpoint, provider_payload)
                sent_effort = reasoning.requested(provider_payload)
                dispatch_started = True
                response = await send_responses_adapter(endpoint, provider_payload)
                received_response = True
                reasoning.observe_dispatch(request, request_id, sent_effort, status=response.status_code)
                quota.observe_response(quota_ticket, response)
                shadow_retry_hint = shadow.response_hint(response)
                content = response.content
                quota.observe_body(quota_ticket, content)
                first_response_at = datetime.utcnow().isoformat()
                content_type = response.headers.get("content-type", "")
                raw_text = content.decode("utf-8", errors="replace")
                if api_mode == "codex_responses" and response_indicates_token_expired(response.status_code, raw_text):
                    error_msg = codex_reauth_message(provider_name)
                    mark_provider_reauth_required(provider_name, error_msg)
                    record_attempt(number, provider_name, provider_model, response.status_code, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, response.status_code, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
                    last_error = error_msg
                    continue
                if looks_like_html_response(raw_text, content_type):
                    error_msg = provider_html_error(api_mode, raw_text)
                    if not looks_like_cloudflare_challenge(raw_text):
                        return terminal_failure(error_policy.Diagnostic("invalid_provider_response"), action="invalid_response")
                    set_provider_cooldown(endpoint, PROVIDER_TRANSIENT_COOLDOWN_SECONDS)
                    record_attempt(number, provider_name, provider_model, 502, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, 502, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
                    last_error = f"{provider_name} returned HTML challenge: {error_msg}"
                    continue
                if response.status_code == 200:
                    if "text/event-stream" in content_type.lower() or raw_text.lstrip().startswith(("event:", "data:")):
                        completion = error_policy.SSECompletion("responses")
                        completion.feed(content)
                        completion.finish()
                        text = extract_response_text_from_sse(content)
                    else:
                        text = extract_response_text(error_policy.responses_json(content))
                    clear_provider_cooldown(endpoint)
                    if "codex_note_success" in globals():
                        codex_note_success(endpoint)
                    record_attempt(number, provider_name, provider_model, 200, "success", None, attempt_started_at, attempt_started_monotonic)
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, 200, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, text, None, request_id=request_id)
                    if payload.get("stream"):
                        return StreamingResponse(sse_chat_chunks(provider_model, text), status_code=200, media_type="text/event-stream")
                    return Response(json.dumps(chat_completion_from_text(provider_model, text), ensure_ascii=False), status_code=200, media_type="application/json")
                if error_policy.ambiguous_status(response.status_code, raw_text):
                    apply_provider_cooldown_from_response(endpoint, response)
                    return terminal_failure(error_policy.Diagnostic("execution_uncertain", upstream_status=response.status_code))
                error_msg = raw_text
                retry_model = codex_note_error(endpoint, response.status_code, error_msg) if "codex_note_error" in globals() else False
                if fallback_client_error and response.status_code in FREE_POOL_CLIENT_ERROR_STATUSES:
                    free_pool_unavailable_cooldown(endpoint, response.status_code, error_msg)
                    if first_client_error is None or (first_client_error[0] in {404, 410} and response.status_code in {400, 422}):
                        first_client_error = (response.status_code, content, response.headers.get("content-type", "application/json"), provider_name, provider_model, error_msg, first_response_at)
                    record_attempt(number, provider_name, provider_model, response.status_code, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    continue
                if retry_model or response.status_code in fallback_statuses:
                    apply_provider_cooldown_from_response(endpoint, response, retry_deadlines=reported_retry_deadlines)
                    record_attempt(number, provider_name, provider_model, response.status_code, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    last_error = error_policy.status_diagnostic(response.status_code, error_msg) or error_policy.Diagnostic("provider_unavailable")
                    continue
                record_attempt(number, provider_name, provider_model, response.status_code, "returned_error", error_msg, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing(first_response_at)
                insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, response.status_code, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
                return Response(content, status_code=response.status_code, media_type=response.headers.get("content-type", "application/json"))

            headers = build_provider_headers(endpoint)
            target_url = resolve_endpoint_url(endpoint)
            request_obj = http_client.build_request("POST", target_url, json=provider_payload, headers=headers)
            quota_ticket = quota.observe_start(endpoint, provider_payload)
            sent_effort = reasoning.requested(provider_payload)
            dispatch_started = True
            response = await http_client.send(request_obj, stream=True)
            received_response = True
            quota.observe_response(quota_ticket, response)
            shadow_retry_hint = shadow.response_hint(response)
            content_type = response.headers.get("content-type", "application/json")
            if response.status_code != 200:
                initial_content = await response.aread()
                quota.observe_body(quota_ticket, initial_content)
                initial_error_text = initial_content.decode("utf-8", errors="replace")
                if is_unsupported_reasoning_content_error(response.status_code, initial_error_text):
                    sanitized_payload = payload_without_reasoning_content(provider_payload)
                    if sanitized_payload != provider_payload:
                        record_attempt(number, provider_name, provider_model, response.status_code, "retry_sanitized", initial_error_text, attempt_started_at, attempt_started_monotonic)
                        await response.aclose()
                        provider_payload = sanitized_payload
                        number, attempt_started_at, attempt_started_monotonic = begin_attempt()
                        shadow_ticket = shadow.observe_start(endpoint)
                        shadow_retry_hint = None
                        request_obj = http_client.build_request("POST", target_url, json=provider_payload, headers=headers)
                        quota_ticket = quota.observe_start(endpoint, provider_payload)
                        received_response = False
                        response = await http_client.send(request_obj, stream=True)
                        received_response = True
                        quota.observe_response(quota_ticket, response)
                        shadow_retry_hint = shadow.response_hint(response)
                        content_type = response.headers.get("content-type", "application/json")
            if response.status_code == 200:
                reasoning.observe_dispatch(request, request_id, sent_effort, status=response.status_code)
                if payload.get("stream") and "application/json" not in content_type.lower():
                    async def proxy_stream() -> Any:
                        first_response_at: Optional[str] = None
                        captured = bytearray()
                        error_msg: Optional[str] = None
                        stream_outcome = "cancelled"
                        completion = error_policy.SSECompletion("chat")
                        try:
                            async for chunk in response.aiter_bytes():
                                completion.feed(chunk)
                                quota.observe_bytes(quota_ticket, chunk)
                                if chunk and first_response_at is None:
                                    first_response_at = datetime.utcnow().isoformat()
                                if chunk and len(captured) < 12000:
                                    captured.extend(chunk[: 12000 - len(captured)])
                                yield chunk
                            completion.finish()
                            stream_outcome = "completed"
                        except asyncio.CancelledError:
                            error_msg = "Stream cancelled by client"
                            raise
                        except Exception:
                            stream_outcome = "interrupted"
                            error_msg = "Upstream stream interrupted"
                            raise
                        finally:
                            await response.aclose()
                            if stream_outcome == "completed":
                                clear_provider_cooldown(endpoint)
                            elif stream_outcome == "interrupted":
                                set_provider_cooldown(endpoint, PROVIDER_TIMEOUT_COOLDOWN_SECONDS)
                            if stream_outcome != "completed" and error_msg is None:
                                error_msg = "Stream stopped before completion"
                            record_attempt(number, provider_name, provider_model, 200,
                                           ("success" if stream_outcome == "completed"
                                            else "stream_error" if stream_outcome == "interrupted"
                                            else "stream_cancelled"),
                                           error_msg, attempt_started_at, attempt_started_monotonic)
                            ended_at, first_ms, total_ms = timing(first_response_at)
                            output_text = extract_output_from_body(bytes(captured), content_type) if captured else ""
                            insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, 200, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, output_text, error_msg, request_id=request_id, stream_outcome=stream_outcome)
                    return StreamingResponse(proxy_stream(), status_code=200, media_type=content_type)
                content = await response.aread()
                quota.observe_body(quota_ticket, content)
                await response.aclose()
                first_response_at = datetime.utcnow().isoformat()
                raw_text = content.decode("utf-8", errors="replace")
                if looks_like_html_response(raw_text, content_type):
                    error_msg = provider_html_error(api_mode, raw_text)
                    if not looks_like_cloudflare_challenge(raw_text):
                        return terminal_failure(error_policy.Diagnostic("invalid_provider_response"), action="invalid_response")
                    set_provider_cooldown(endpoint, PROVIDER_TRANSIENT_COOLDOWN_SECONDS)
                    record_attempt(number, provider_name, provider_model, 502, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, 502, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
                    last_error = f"{provider_name} returned HTML challenge: {error_msg}"
                    continue
                error_policy.chat_json(content)
                clear_provider_cooldown(endpoint)
                record_attempt(number, provider_name, provider_model, response.status_code, "success", None, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing(first_response_at)
                output_text = extract_output_from_body(content, content_type)
                insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, response.status_code, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, output_text, None, request_id=request_id)
                return Response(content, status_code=200, media_type=content_type)

            content = await response.aread()
            quota.observe_body(quota_ticket, content)
            await response.aclose()
            first_response_at = datetime.utcnow().isoformat()
            error_msg = content.decode("utf-8", errors="replace")
            if error_policy.ambiguous_status(response.status_code, error_msg):
                apply_provider_cooldown_from_response(endpoint, response)
                return terminal_failure(error_policy.Diagnostic("execution_uncertain", upstream_status=response.status_code))
            if fallback_client_error and response.status_code in FREE_POOL_CLIENT_ERROR_STATUSES:
                free_pool_unavailable_cooldown(endpoint, response.status_code, error_msg)
                if first_client_error is None or (first_client_error[0] in {404, 410} and response.status_code in {400, 422}):
                    first_client_error = (response.status_code, content, content_type, provider_name, provider_model, error_msg, first_response_at)
                record_attempt(number, provider_name, provider_model, response.status_code, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                continue
            if response.status_code in fallback_statuses:
                apply_provider_cooldown_from_response(endpoint, response, retry_deadlines=reported_retry_deadlines)
                record_attempt(number, provider_name, provider_model, response.status_code, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                last_error = error_policy.status_diagnostic(response.status_code, error_msg) or error_policy.Diagnostic("provider_unavailable")
                continue
            record_attempt(number, provider_name, provider_model, response.status_code, "returned_error", error_msg, attempt_started_at, attempt_started_monotonic)
            ended_at, first_ms, total_ms = timing(first_response_at)
            insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, response.status_code, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
            return Response(content, status_code=response.status_code, media_type=content_type)
        except asyncio.CancelledError:
            from anyio import CancelScope
            with CancelScope(shield=True):
                if response is not None:
                    await response.aclose()
                diagnostic = error_policy.Diagnostic("client_cancelled")
                record_attempt(number, provider_name, provider_model, 499, "stream_cancelled",
                               diagnostic, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing()
                insert_log(api_key_value, api_key_name, requested_model, requested_model,
                    provider_name, provider_model, 499, started_at, None, ended_at, first_ms,
                    total_ms, prompt_text, None, diagnostic, request_id=request_id, stream_outcome="cancelled")
            raise
        except ComputeQueueError as exc:
            last_queue_error = exc
            last_error = error_policy.queue(exc.reason)
            record_attempt(number, provider_name, provider_model, exc.status_code,
                           "compute_queue_skip", last_error,
                           attempt_started_at, attempt_started_monotonic)
            continue
        except ComputeInferenceError as exc:
            # A local worker may already have executed; do not automatically
            # run the same request on another worker or external provider.
            error_msg = error_policy.Diagnostic("execution_uncertain" if exc.outcome == "uncertain" else "invalid_provider_response")
            record_attempt(number, provider_name, provider_model, exc.status_code,
                           "compute_no_retry", error_msg, attempt_started_at, attempt_started_monotonic)
            ended_at, first_ms, total_ms = timing()
            insert_log(api_key_value, api_key_name, requested_model, requested_model,
                       provider_name, provider_model, exc.status_code, started_at, None,
                       ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
            raise HTTPException(exc.status_code, str(exc),
                                headers={"X-Request-ID":request_id,"X-Compute-Error":exc.reason}) from exc
        except HTTPException as exc:
            if response is not None:
                await response.aclose()
            code = "privacy_restricted" if exc.status_code == 403 else "invalid_request" if exc.status_code == 400 else "worker_unavailable"
            return terminal_failure(error_policy.Diagnostic(code), exc.status_code, action="returned_error")
        except error_policy.InvalidProviderResponse:
            if response is not None:
                await response.aclose()
            return terminal_failure(error_policy.Diagnostic("invalid_provider_response"), action="invalid_response")
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if response is not None:
                await response.aclose()
            set_provider_cooldown(endpoint, PROVIDER_TIMEOUT_COOLDOWN_SECONDS)
            category = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
            diagnostic = error_policy.transport(exc, received_response or compute_returned or endpoint.get("api_mode") == "compute_worker")
            if diagnostic.code == "execution_uncertain":
                return terminal_failure(diagnostic, health_category=category)
            record_attempt(number, provider_name, provider_model, 502, "fallback_exception",
                           diagnostic, attempt_started_at, attempt_started_monotonic, health_category=category)
            last_error = diagnostic
            continue
        except Exception:
            if response is not None:
                await response.aclose()
            code = "execution_uncertain" if dispatch_started or compute_returned else "internal_error"
            return terminal_failure(error_policy.Diagnostic(code), action="uncertain_no_retry" if code == "execution_uncertain" else "internal_error")

    rejection = error_policy.aggregate_preflight(preflight_errors, attempt_no)
    if rejection is not None:
        final_status = error_policy.public_status(rejection)
        ended_at, first_ms, total_ms = timing()
        insert_log(api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model, final_status, started_at, None,
                        ended_at, first_ms, total_ms, prompt_text, None, rejection, request_id=request_id)
        return JSONResponse({"detail": str(rejection), "error": {
            "message": str(rejection), **rejection.metadata()}}, status_code=final_status,
            headers={"X-Request-ID": request_id})

    if first_client_error is not None:
        client_status, content, content_type, provider_name, provider_model, error_msg, first_response_at = first_client_error
        ended_at, first_ms, total_ms = timing(first_response_at)
        public_status = 503 if client_status in {404, 410} else client_status
        insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, public_status, started_at, first_response_at, ended_at, first_ms, total_ms, prompt_text, None, error_msg, request_id=request_id)
        if public_status == 503:
            return free_pool_unavailable_response()
        return Response(content, status_code=client_status, media_type=content_type)

    if unavailable_skip is not None:
        provider_name, provider_model, unavailable_reason = unavailable_skip
        ended_at, first_ms, total_ms = timing(None)
        insert_log(api_key_value, api_key_name, requested_model, requested_model, provider_name, provider_model, 503, started_at, None, ended_at, first_ms, total_ms, prompt_text, None, unavailable_reason, request_id=request_id)
        return free_pool_unavailable_response()

    ended_at, first_ms, total_ms = timing(None)
    last_endpoint = endpoints[-1] if endpoints else {}
    queue_failed = last_queue_error is not None and last_error == error_policy.queue(last_queue_error.reason)
    unsupported = reasoning_skips > 0 and reasoning_skips == attempt_no
    retry = quota_retry(requested_model, payload) if quota_retry and not queue_failed else None
    if retry is not None:
        return log_codex_quota_retry(
            retry, api_key_record, requested_model, started_at, request_id=request_id,
            provider=str(last_endpoint.get("name", "unknown")),
            provider_model=str(last_endpoint.get("model", "unknown")), total_ms=total_ms,
        )
    reported_retry = reported_provider_retry(reported_retry_deadlines)
    if reported_retry is not None and not queue_failed:
        delay, endpoint = reported_retry
        message = "Provider rate limit reached. Retry after the indicated delay."
        insert_log(api_key_value, api_key_name, requested_model, requested_model,
                   str(endpoint.get("name", "unknown")), str(endpoint.get("model", "unknown")),
                   429, started_at, None, ended_at, first_ms, total_ms, prompt_text, None,
                   message, request_id=request_id, retry_after_seconds=delay)
        return JSONResponse({"error": {"message": message, "code": "rate_limit_exceeded"}},
                            status_code=429, headers={"Retry-After": str(delay)})
    if unsupported:
        last_error = error_policy.Diagnostic("unsupported_feature")
    final_status = 422 if unsupported else last_queue_error.status_code if queue_failed else 502
    insert_log(api_key_value, api_key_name, requested_model, requested_model, str(last_endpoint.get("name", "unknown")), str(last_endpoint.get("model", "unknown")), final_status, started_at, None, ended_at, first_ms, total_ms, prompt_text, None, last_error, request_id=request_id)
    if queue_failed:
        last_queue_error.headers={**(last_queue_error.headers or {}),"X-Request-ID":request_id,
                                  "X-Compute-Error":last_queue_error.reason}
        raise last_queue_error
    if isinstance(last_error, error_policy.Diagnostic):
        return JSONResponse({"detail": str(last_error), "error": {
            "message": str(last_error), **last_error.metadata()}},
            status_code=final_status, headers={"X-Request-ID": request_id})
    raise HTTPException(status_code=final_status, detail=last_error or "All provider endpoints failed")


@app.get("/admin/keys", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_keys(request: Request) -> Any:
    return templates.TemplateResponse(request=request, name="keys.html", context={"api_keys": list_api_keys()})


@app.post("/admin/keys/new", dependencies=[Depends(verify_admin)])
async def admin_keys_new(name: str = Form(...)) -> RedirectResponse:
    create_api_key(name)
    return RedirectResponse(url="/admin/keys", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/keys/{key_id}/delete", dependencies=[Depends(verify_admin)])
async def admin_keys_delete(key_id: int) -> RedirectResponse:
    delete_api_key(key_id)
    return RedirectResponse(url="/admin/keys", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin/logs/attempts", dependencies=[Depends(verify_admin)])
def admin_log_provider_attempts(request_id: str) -> JSONResponse:
    if len(request_id) != 32 or any(ch not in "0123456789abcdef" for ch in request_id):
        raise HTTPException(400, "Invalid request ID")
    with get_db_connection() as conn:
        rows = conn.execute(
            "SELECT attempt_no, provider_name, provider_model, action, status_code, "
            + ", ".join(reasoning.ATTEMPT_FIELDS)
            + " FROM ProviderAttempts WHERE request_id=? ORDER BY attempt_no LIMIT 100",
            (request_id,),
        ).fetchall()
    return JSONResponse({"attempts": [dict(row) for row in rows]}, headers={"Cache-Control": "no-store"})


@app.get("/admin/logs", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_logs(request: Request) -> Any:
    return templates.TemplateResponse(request=request, name="logs.html", context={"logs": list_logs(limit=50)})


@app.get("/admin/config", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_config(request: Request, message: Optional[str] = None) -> Any:
    with config_lock:
        yaml_text = yaml.safe_dump(config_data, sort_keys=False)
    return templates.TemplateResponse(
        request=request,
        name="config.html",
        context={"yaml_text": yaml_text, "message": message},
    )


@app.post("/admin/config/save", dependencies=[Depends(verify_admin)])
async def admin_config_save(yaml_text: str = Form(...)) -> RedirectResponse:
    try:
        parsed = yaml.safe_load(yaml_text)
        if parsed is None:
            parsed = {}
        save_config(parsed)
        return RedirectResponse(url="/admin/config", status_code=status.HTTP_303_SEE_OTHER)
    except yaml.YAMLError as exc:
        return HTMLResponse(content=f"Invalid YAML: {exc}", status_code=400)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)


@app.get("/admin/groups", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_groups(request: Request, message: Optional[str] = None) -> Any:
    from compute_catalog import CATALOG
    from audio_transcriptions import AUDIO_MODE, transcription_groups
    # Group editing needs names and model IDs, never provider credentials.
    configured = get_providers()
    providers = [{"name": p["name"], "models": p["models"]} for p in configured if p["name"] != "compute"]
    speech_providers = [{"name": p["name"], "models": p["models"]} for p in configured
                        if p.get("api_mode") == AUDIO_MODE]
    providers.append({"name": "compute", "models": ["local/" + mid for mid in CATALOG]})
    return templates.TemplateResponse(
        request=request,
        name="groups.html",
        context={"groups": get_groups(), "providers": providers, "message": message,
                 "reasoning_efforts": reasoning.EFFORTS,
                 "transcription_groups": transcription_groups(),
                 "speech_providers": speech_providers},
    )


@app.post("/admin/api/routing-preferences", dependencies=[Depends(verify_admin)])
async def admin_group_routing_preferences(request: Request):
    from compute_plane import require_admin_write
    from routing_preferences import store
    import sys
    require_admin_write(request)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Invalid JSON") from exc
    if not isinstance(body, dict) or set(body) != {"group", "preferences"}:
        raise HTTPException(400, "Expected group and preferences (or null to reset)")
    return JSONResponse(store(sys.modules[__name__], body["group"], body["preferences"]),
                        headers={"Cache-Control": "no-store"})


@app.post("/admin/groups", dependencies=[Depends(verify_admin)])
async def admin_groups_add(
    name: str = Form(...),
    description: str = Form(""),
    strategy: str = Form("round_robin"),
    member_provider: List[str] = Form(default=[]),
    member_model: List[str] = Form(default=[]),
    member_type: List[str] = Form(default=[]),
    member_group: List[str] = Form(default=[]),
    reasoning_mode: Optional[str] = Form(None),
    reasoning_effort: Optional[str] = Form(None),
) -> RedirectResponse:
    members = normalize_group_members(member_provider, member_model, member_type, member_group)
    save_group(name, description, strategy, members,
               reasoning_mode=reasoning_mode, reasoning_effort=reasoning_effort)
    return RedirectResponse(url=f"/admin/groups?message=Created+group:+{quote(name.strip())}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/groups/{group_name}/save", dependencies=[Depends(verify_admin)])
async def admin_groups_save(
    group_name: str,
    name: str = Form(...),
    description: str = Form(""),
    strategy: str = Form("round_robin"),
    member_provider: List[str] = Form(default=[]),
    member_model: List[str] = Form(default=[]),
    member_type: List[str] = Form(default=[]),
    member_group: List[str] = Form(default=[]),
    reasoning_mode: Optional[str] = Form(None),
    reasoning_effort: Optional[str] = Form(None),
) -> RedirectResponse:
    members = normalize_group_members(member_provider, member_model, member_type, member_group)
    save_group(name, description, strategy, members, original_name=group_name,
               reasoning_mode=reasoning_mode, reasoning_effort=reasoning_effort)
    return RedirectResponse(url=f"/admin/groups?message=Saved+group:+{quote(name.strip())}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/groups/{group_name}/delete", dependencies=[Depends(verify_admin)])
async def admin_groups_delete(group_name: str) -> RedirectResponse:
    delete_group(group_name)
    return RedirectResponse(url=f"/admin/groups?message=Deleted+group:+{quote(group_name)}", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin/providers", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_providers(request: Request, message: Optional[str] = None) -> Any:
    from audio_speech import public_providers
    providers = get_providers()
    return templates.TemplateResponse(
        request=request,
        name="providers.html",
        context={
            "providers": providers,
            "message": message,
            "reasoning_efforts": reasoning.EFFORTS,
            "codex_exists": any(provider.get("name") == "codex" for provider in providers),
            "synthesis_providers": public_providers(),
        },
    )


@app.post("/admin/providers/codex-device/start", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
async def admin_providers_codex_device_start(
    request: Request,
    name: str = Form(...),
    description: str = Form(""),
    replace_existing: bool = Form(False),
) -> Any:
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Codex profile name is required")
    if find_provider(clean_name) is not None and not replace_existing:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Provider '{clean_name}' already exists")
    client_id = get_default_codex_provider()["client_id"]
    device = await request_codex_device_code(client_id)
    if not device.get("user_code") or not device.get("device_auth_id"):
        raise HTTPException(status_code=502, detail=f"Invalid Codex device-code response: {device}")
    login_id = uuid.uuid4().hex
    oauth_state_store[login_id] = {
        "provider": clean_name,
        "description": description.strip(),
        "created_at": datetime.utcnow().isoformat(),
        "client_id": client_id,
        "device_auth_id": device["device_auth_id"],
        "user_code": device["user_code"],
        "interval": device["interval"],
        "replace_existing": replace_existing,
    }
    return templates.TemplateResponse(
        request=request,
        name="codex_device.html",
        context={
            "login_id": login_id,
            "profile_name": clean_name,
            "verification_url": device["verification_url"],
            "user_code": device["user_code"],
            "interval": device["interval"],
        },
    )


@app.get("/admin/providers/codex-device/{login_id}/status", dependencies=[Depends(verify_admin)])
async def admin_providers_codex_device_status(login_id: str) -> JSONResponse:
    state_data = oauth_state_store.get(login_id)
    if not state_data:
        return JSONResponse({"status": "expired", "message": "Login state expired or already completed."}, status_code=404)
    created = datetime.fromisoformat(state_data["created_at"])
    if datetime.utcnow() - created > timedelta(minutes=15):
        oauth_state_store.pop(login_id, None)
        return JSONResponse({"status": "expired", "message": "Device code expired. Start again."}, status_code=410)
    code_resp = await poll_codex_device_authorization(state_data["device_auth_id"], state_data["user_code"])
    if code_resp is None:
        return JSONResponse({"status": "pending", "message": "Waiting for OpenAI device login..."})
    authorization_code = code_resp.get("authorization_code")
    code_verifier = code_resp.get("code_verifier")
    if not authorization_code or not code_verifier:
        raise HTTPException(status_code=502, detail=f"Codex device auth response missing authorization_code/code_verifier: {code_resp}")
    tokens = await exchange_codex_device_code(state_data["client_id"], authorization_code, code_verifier)
    upsert_codex_profile(
        name=state_data["provider"],
        access_token=tokens.get("access_token", ""),
        refresh_token=tokens.get("refresh_token", ""),
        description=state_data.get("description", ""),
    )
    oauth_state_store.pop(login_id, None)
    action = "re-authenticated" if state_data.get("replace_existing") else "logged in and added"
    return JSONResponse({"status": "complete", "message": f"Codex profile '{state_data['provider']}' {action} for gpt-5.5."})


@app.post("/admin/providers/codex-token", response_class=RedirectResponse, dependencies=[Depends(verify_admin)])
async def admin_providers_add_codex_token(
    name: str = Form(...),
    access_token: str = Form(""),
    refresh_token: str = Form(""),
    description: str = Form(""),
) -> RedirectResponse:
    add_codex_profile(name=name, access_token=access_token, refresh_token=refresh_token, description=description)
    return RedirectResponse(url=f"/admin/providers?message=Added+Codex+profile+and+gpt-5.5+pool+member:+{quote(name.strip())}", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin/providers/{name}/oauth/login", dependencies=[Depends(verify_admin)])
def admin_provider_oauth_login(name: str, request: Request) -> RedirectResponse:
    provider = find_provider(name)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{name}' not found")
    if not provider.get("oauth"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Provider '{name}' is not configured for OAuth")
    authorize_url = provider.get("authorize_url")
    client_id = provider.get("client_id")
    if not authorize_url or not client_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Provider '{name}' OAuth configuration is incomplete")
    state = uuid.uuid4().hex
    oauth_state_store[state] = {"provider": name, "created_at": datetime.utcnow().isoformat()}
    redirect_url = build_oauth_authorize_url(request, provider, state)
    return RedirectResponse(url=redirect_url)


@app.get("/admin/providers/{name}/oauth/callback")
async def admin_provider_oauth_callback(name: str, request: Request, code: Optional[str] = None, state: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
    if error:
        return RedirectResponse(url=f"/admin/providers?message=OAuth+error:+{quote(error)}")
    if not code or not state:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing OAuth code or state")
    stored = oauth_state_store.pop(state, None)
    if not stored or stored.get("provider") != name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OAuth state")
    provider = find_provider(name)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{name}' not found")
    token_data = await exchange_oauth_code(request, provider, code)
    with config_lock:
        provider["access_token"] = token_data.get("access_token")
        if token_data.get("refresh_token"):
            provider["refresh_token"] = token_data.get("refresh_token")
        if token_data.get("expires_at"):
            provider["expires_at"] = token_data.get("expires_at")
        provider["api_key"] = token_data.get("access_token")
        save_config(config_data)
    return RedirectResponse(url="/admin/providers?message=OAuth+login+completed")


@app.post("/admin/providers/test", dependencies=[Depends(verify_admin)])
async def admin_providers_test(
    name: str = Form(""),
    base_url: str = Form(...),
    api_key: str = Form(""),
    models: str = Form(""),
    prompt: str = Form("Reply with OK."),
    reasoning_effort: str = Form(""),
) -> JSONResponse:
    fields = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
    result = await test_provider_candidate(name=name, base_url=base_url, api_key=api_key, models_text=models, prompt=prompt, **fields)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@app.post("/admin/providers/test-all", dependencies=[Depends(verify_admin)])
async def admin_providers_test_all(prompt: str = Form("Reply with OK."), reasoning_effort: str = Form("")) -> JSONResponse:
    playground_reasoning_fields(reasoning_effort)
    fields = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
    result = await test_all_provider_models(prompt=prompt, **fields)
    return JSONResponse(result, status_code=200 if result.get("success") else 207)


@app.post("/admin/providers", dependencies=[Depends(verify_admin)])
async def admin_providers_add(
    name: str = Form(...),
    base_url: str = Form(...),
    api_key: str = Form(""),
    description: str = Form(""),
    models: str = Form(""),
) -> RedirectResponse:
    discovered = parse_models_text(models)
    if not discovered:
        discovered = await discover_models(base_url.strip(), api_key.strip())
    if not discovered:
        discovered = [name.strip()]
    add_provider(name=name.strip(), base_url=base_url.strip(), api_key=api_key.strip(), description=description.strip(), models=discovered)
    return RedirectResponse(url="/admin/providers", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/providers/audio-transcriptions", dependencies=[Depends(verify_admin)])
async def admin_providers_add_audio_transcriptions(
    name: str = Form(...),
    base_url: str = Form(...),
    models: str = Form(...),
    api_key: str = Form(""),
    description: str = Form(""),
) -> RedirectResponse:
    name = name.strip()
    base_url = base_url.strip().rstrip("/")
    if not name:
        raise HTTPException(status_code=400, detail="A provider name is required")
    try:
        url = urlparse(base_url)
        if (
            url.scheme not in {"http", "https"} or not url.hostname
            or url.username is not None or url.password is not None
            or url.params or url.query or url.fragment or any(char.isspace() for char in base_url)
        ):
            raise ValueError
        _ = url.port
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Enter an HTTP(S) transcription URL without credentials, a query, or a fragment",
        ) from None
    if url.path.rstrip("/").endswith(("/chat/completions", "/responses", "/audio/speech")):
        raise HTTPException(status_code=400, detail="Enter a transcription endpoint, not a chat or speech synthesis endpoint")
    add_provider(
        name=name,
        base_url=base_url,
        api_key=api_key.strip(),
        description=description.strip(),
        models=parse_models_text(models),
        extra={"api_mode": "openai_audio_transcriptions"},
    )
    return RedirectResponse(
        url=f"/admin/providers?message=Added+speech-to-text+provider:+{quote(name, safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/admin/providers/ollama", dependencies=[Depends(verify_admin)])
async def admin_providers_add_ollama(
    name: str = Form(...),
    base_url: str = Form("http://localhost:11434/v1"),
    models: str = Form(...),
    description: str = Form(""),
) -> RedirectResponse:
    model_list = parse_models_text(models)
    if not model_list:
        model_list = await discover_models(base_url.strip(), "")
    add_provider(
        name=name.strip(),
        base_url=base_url.strip().rstrip("/") or "http://localhost:11434/v1",
        api_key="",
        description=description.strip() or "Ollama OpenAI-compatible local provider",
        models=model_list,
        extra={"api_mode": "openai_chat_completions"},
    )
    return RedirectResponse(url=f"/admin/providers?message=Added+Ollama+provider:+{quote(name.strip())}", status_code=status.HTTP_303_SEE_OTHER)


@app.delete("/admin/providers/{name}", dependencies=[Depends(verify_admin)])
async def admin_providers_delete(name: str) -> Dict[str, Any]:
    delete_provider(name)
    return {"status": "ok", "message": f"Provider '{name}' deleted."}


@app.post("/admin/providers/{name}/delete", dependencies=[Depends(verify_admin)])
async def admin_providers_delete_post(name: str) -> RedirectResponse:
    delete_provider(name)
    return RedirectResponse(url=f"/admin/providers?message=Deleted+provider:+{quote(name)}", status_code=status.HTTP_303_SEE_OTHER)


def playground_chat_targets():
    from audio_transcriptions import AUDIO_MODE
    return [{"name": p["name"], "models": p["models"]} for p in get_providers()
            if p.get("api_mode") != AUDIO_MODE and p["models"] and not p.get("oauth_needs_reauth")]


def parse_playground_history(raw: str):
    if not raw:
        return []
    if len(raw.encode("utf-8")) > 128000:
        raise HTTPException(413, "Conversation context too large; start a new chat")
    try:
        messages = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid conversation context") from None
    if not isinstance(messages, list) or len(messages) > 20 or len(messages) % 2:
        raise HTTPException(400, "Conversation must contain at most 10 complete text exchanges")
    count = 0
    for i, item in enumerate(messages):
        if (not isinstance(item, dict) or set(item) != {"role", "content"}
                or item["role"] != ("user" if i % 2 == 0 else "assistant")
                or not isinstance(item["content"], str) or not item["content"].strip()):
            raise HTTPException(400, "Invalid conversation role or content")
        count += len(item["content"])
    if count > 32000:
        raise HTTPException(413, "Conversation text exceeds limit; start a new chat")
    return messages


@app.get("/admin/playground", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_playground(request: Request, result: Optional[str] = None, provider: Optional[str] = None, status_code: Optional[int] = None, error: Optional[str] = None) -> Any:
    return templates.TemplateResponse(
        request=request,
        name="playground.html",
        context={
            "providers": playground_chat_targets(),
            "groups": get_groups(),
            "compute_models": compute_playground_models(),
            "local_output_caps": playground_output_caps(),
            "reasoning_efforts": reasoning.EFFORTS,
            "result": result,
            "provider": provider,
            "selected_provider": provider,
            "status_code": status_code,
            "error": error,
        },
    )


@app.post("/admin/playground/run", dependencies=[Depends(verify_admin)])
async def admin_playground_run_async(
    request: Request,
    background_tasks: BackgroundTasks,
    provider: str = Form(...),
    model: str = Form(...),
    prompt: str = Form(...),
    image: Optional[UploadFile] = File(None),
    aiproxy_visibility: str = Form("private"),
    reasoning_effort: str = Form(""),
    history: str = Form(""),
    output_tokens: str = Form(""),
) -> JSONResponse:
    if aiproxy_visibility not in ("private", "public"):
        raise HTTPException(400, "Invalid compute prompt visibility")
    conversation = parse_playground_history(history)
    prune_playground_jobs()
    image_data_url, image_filename = await image_upload_to_data_url(image)
    curl_command = build_playground_curl_for_target(
        provider,
        model,
        prompt,
        image_data_url=image_data_url,
        proxy_url=build_aiproxy_chat_completions_url(request),
        visibility=aiproxy_visibility,
        reasoning_effort=reasoning_effort,
        history=conversation,
        output_tokens=output_tokens,
        stream=False,
    )
    job_id = uuid.uuid4().hex
    with playground_jobs_lock:
        playground_jobs[job_id] = {
            "job_id": job_id,
            "status": "pending",
            "success": None,
            "provider": provider,
            "selected_model": model,
            "selected_reasoning": reasoning_effort,
            "prompt": prompt,
            "image_filename": image_filename,
            "curl_command": curl_command,
            "status_code": None,
            "result": None,
            "assistant_text": None,
            "error": None,
            "created_ts": time.time(),
            "created_at": datetime.utcnow().isoformat(),
            "updated_at": datetime.utcnow().isoformat(),
        }
    background_tasks.add_task(run_playground_job, job_id, provider, model, prompt, image_data_url, aiproxy_visibility, reasoning_effort, conversation, output_tokens)
    return JSONResponse({
        "ok": True,
        "pending": True,
        "job_id": job_id,
        "provider": provider,
        "selected_model": model,
        "selected_reasoning": reasoning_effort,
        "prompt": prompt,
        "image_filename": image_filename,
        "curl_command": curl_command,
    })


@app.post("/admin/playground/exact/run", dependencies=[Depends(verify_admin)])
async def admin_playground_exact_run(request: Request, background_tasks: BackgroundTasks) -> JSONResponse:
    """One bounded private replay, separate from ordinary interactive chat."""
    from playground_messages import MessagesTooLarge, MAX_RAW_BYTES, MAX_OUTPUT_TOKENS, validate_messages
    import simpleai_mcp_tools as mcp_tools
    import sys

    origin = request.headers.get("origin", "")
    if (not origin or urlparse(origin).netloc != request.url.netloc
            or request.headers.get("X-SimpleAI-Admin-Action") != "1"):
        raise HTTPException(403, "Same-origin explicit admin action required")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Expected application/json")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_RAW_BYTES:
            raise HTTPException(413, "Conversation request exceeds size limit")
        raw.extend(chunk)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"model", "messages"}:
            raise ValueError("Provide model and messages")
        model = data["model"]
        if not isinstance(model, str) or model not in {g["name"] for g in get_groups()}:
            raise ValueError("Select an existing chat routing group")
        messages = validate_messages(data["messages"])
    except MessagesTooLarge as exc:
        raise HTTPException(413, str(exc)) from None
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid exact conversation: select a chat routing group and supply text-only ordered messages ending in a user turn.") from None

    prune_playground_jobs()
    job_id = uuid.uuid4().hex
    # No provider-specific bypass: both UI and MCP run the identical private,
    # non-streaming request through the existing authenticated proxy API.
    payload = {"model": model, "messages": messages, "stream": False,
               "aiproxy_visibility": "private", "max_tokens": MAX_OUTPUT_TOKENS}
    curl_command = build_curl_command(build_aiproxy_chat_completions_url(request), payload, True)
    set_playground_job(job_id, {"job_id": job_id, "status": "pending", "success": None,
        "provider": "group:" + model, "selected_model": model, "selected_reasoning": "",
        "created_ts": time.time(), "created_at": datetime.utcnow().isoformat(),
        "curl_command": curl_command})

    async def run():
        try:
            result = await mcp_tools._playground(sys.modules[__name__], app, {
                "model": model, "messages": messages, "max_tokens": MAX_OUTPUT_TOKENS, "confirm": True})
            success = result.get("status_code") == 200 and not result.get("text_truncated")
            set_playground_job(job_id, {"status": "done", "success": success,
                "result": json.dumps(result, ensure_ascii=False),
                "assistant_text": result.get("text") or result.get("error_category") or "No text returned",
                "status_code": result.get("status_code"), "provider": result.get("provider_name") or "group:" + model,
                "provider_model": result.get("provider_model"), "request_id": result.get("request_id"),
                "target_type": "group", "error": None if success else "Exact replay failed or was truncated"})
        except Exception:
            # Do not expose exceptions, upstream credentials or message contents on failure.
            set_playground_job(job_id, {"status": "error", "success": False, "result": None,
                "assistant_text": "Exact replay failed. Check request diagnostics.", "status_code": 502,
                "error": "Exact replay failed"})

    background_tasks.add_task(run)
    return JSONResponse({"ok": True, "pending": True, "job_id": job_id,
                         "provider": "group:" + model, "selected_model": model,
                         "curl_command": curl_command}, headers={"Cache-Control": "no-store"})


@app.get("/admin/playground/jobs/{job_id}", dependencies=[Depends(verify_admin)])
async def admin_playground_job_status(job_id: str) -> JSONResponse:
    job = get_playground_job(job_id)
    if job is None:
        return JSONResponse({"ok": False, "status": "missing", "error": "Playground job not found or expired"}, status_code=404)
    return JSONResponse({"ok": True, **job})


@app.post("/admin/playground", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
async def admin_playground_run(
    request: Request,
    provider: str = Form(...),
    model: str = Form(...),
    prompt: str = Form(...),
    image: Optional[UploadFile] = File(None),
    aiproxy_visibility: str = Form("private"),
    reasoning_effort: str = Form(""),
    output_tokens: str = Form(""),
) -> Any:
    try:
        image_data_url, image_filename = await image_upload_to_data_url(image)
        response = await test_playground_target(provider, model, prompt, image_data_url=image_data_url, visibility=aiproxy_visibility, reasoning_effort=reasoning_effort, **({"output_tokens": output_tokens} if output_tokens else {}))
        response["curl_command"] = build_playground_curl_for_target(
            provider,
            model,
            prompt,
            image_data_url=image_data_url,
            proxy_url=build_aiproxy_chat_completions_url(request),
            visibility=aiproxy_visibility,
            reasoning_effort=reasoning_effort,
            output_tokens=output_tokens, stream=False,
        )
        error = None if response.get("success") else response.get("response")
    except HTTPException as exc:
        response = {"success": False, "provider": provider, "status_code": exc.status_code, "response": str(exc.detail), "assistant_text": str(exc.detail), "curl_command": ""}
        image_filename = image.filename if image and image.filename else ""
        error = str(exc.detail)
    return templates.TemplateResponse(
        request=request,
        name="playground.html",
        context={
            "providers": playground_chat_targets(),
            "groups": get_groups(),
            "compute_models": compute_playground_models(),
            "local_output_caps": playground_output_caps(),
            "reasoning_efforts": reasoning.EFFORTS,
            "result": response.get("response"),
            "assistant_text": response.get("assistant_text"),
            "curl_command": response.get("curl_command"),
            "provider": response.get("provider"),
            "selected_model": model,
            "selected_reasoning": reasoning_effort,
            "sent_reasoning_effort": response.get("sent_reasoning_effort"),
            "reasoning_tokens": response.get("reasoning_tokens"),
            "status_code": response.get("status_code"),
            "error": error,
            "selected_provider": provider,
            "prompt": prompt,
            "image_filename": image_filename,
        },
    )


@app.post("/admin/config/update", dependencies=[Depends(verify_admin)])
async def api_config_update(payload: Dict[str, Any]) -> Dict[str, Any]:
    save_config(payload)
    return {"status": "ok", "message": "Configuration updated."}


@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(verify_admin)])
def admin_root(request: Request) -> RedirectResponse:
    return RedirectResponse(url="/admin/keys")
