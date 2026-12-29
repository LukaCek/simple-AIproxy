"""Account-scoped Codex model discovery, quota persistence and runtime routing.

The Codex /models catalog is account-specific but is not an entitlement guarantee.
A model_not_found inference response is therefore remembered separately.
No OAuth token or response body is persisted in the registry database.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse, urlunparse

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

import codex_usage_entrypoint as usage
import codex_pricing
import codex_benchmarks

_impl: Any = None
_model_task: asyncio.Task | None = None
_usage_task: asyncio.Task | None = None
_original_usage_fetch: Any = None
_original_resolver: Any = None
_original_headers: Any = None
_original_provider_list: Any = None
_original_startup: Any = None
_original_shutdown: Any = None

MODEL_REFRESH_SECONDS = max(60, int(os.getenv("CODEX_MODEL_REFRESH_SECONDS", "300")))
USAGE_REFRESH_SECONDS = max(60, int(os.getenv("CODEX_USAGE_REFRESH_SECONDS", "180")))
CLIENT_VERSION = "0.177.4"  # Known stable fallback; not a model entitlement.
CLIENT_VERSION_OVERRIDE = os.getenv("CODEX_CLIENT_VERSION", "").strip()
RELEASE_URL = "https://api.github.com/repos/openai/codex/releases/latest"
RELEASE_REFRESH_SECONDS = 6 * 60 * 60
RELEASE_RETRY_SECONDS = 15 * 60
_release_retry_at = 0.0
CATALOG_STALE_SECONDS = max(300, int(os.getenv("CODEX_CATALOG_MAX_AGE_SECONDS", "86400")))
REJECTED_MODEL_SECONDS = max(60, int(os.getenv("CODEX_REJECTED_MODEL_SECONDS", "1800")))


def _conn():
    return _impl.get_db_connection()


def init_schema() -> None:
    with _conn() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS CodexCatalogs (
                provider TEXT PRIMARY KEY,
                etag TEXT, checked_at REAL, updated_at REAL,
                error TEXT, client_version TEXT
            );
            CREATE TABLE IF NOT EXISTS CodexClientRelease (
                singleton INTEGER PRIMARY KEY CHECK (singleton=1),
                version TEXT NOT NULL, checked_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS CodexModels (
                provider TEXT NOT NULL, slug TEXT NOT NULL,
                display_name TEXT NOT NULL, position INTEGER NOT NULL,
                is_default INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (provider, slug)
            );
            CREATE TABLE IF NOT EXISTS CodexQuota (
                provider TEXT PRIMARY KEY,
                payload TEXT NOT NULL, checked_at REAL NOT NULL, error TEXT
            );
            CREATE TABLE IF NOT EXISTS CodexBlocks (
                provider TEXT NOT NULL, slug TEXT NOT NULL,
                reason TEXT NOT NULL, until_at REAL NOT NULL,
                observed_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (provider, slug)
            );
        """)
        if "client_version" not in {row["name"] for row in db.execute("PRAGMA table_info(CodexCatalogs)")}:
            db.execute("ALTER TABLE CodexCatalogs ADD COLUMN client_version TEXT")
        if "reasoning_efforts" not in {row["name"] for row in db.execute("PRAGMA table_info(CodexModels)")}:
            db.execute("ALTER TABLE CodexModels ADD COLUMN reasoning_efforts TEXT")
            db.execute("UPDATE CodexCatalogs SET etag=NULL")
        if "observed_at" not in {row["name"] for row in db.execute("PRAGMA table_info(CodexBlocks)")}:
            db.execute("ALTER TABLE CodexBlocks ADD COLUMN observed_at REAL NOT NULL DEFAULT 0")


def _release_cache() -> tuple[str, float]:
    with _conn() as db:
        row = db.execute("SELECT version,checked_at FROM CodexClientRelease WHERE singleton=1").fetchone()
    return (row["version"], row["checked_at"]) if row else (CLIENT_VERSION, 0.0)


def active_client_version() -> str:
    return CLIENT_VERSION_OVERRIDE or _release_cache()[0]


async def refresh_client_release() -> str:
    """Get the official stable release tag, independently of any OAuth account."""
    global _release_retry_at
    if CLIENT_VERSION_OVERRIDE:
        return CLIENT_VERSION_OVERRIDE
    version, checked = _release_cache()
    now = time.time()
    if not _impl.http_client or now < _release_retry_at or (checked and now - checked < RELEASE_REFRESH_SECONDS):
        return version
    # Gate concurrent callers and bound retries if GitHub is temporarily unavailable.
    _release_retry_at = now + RELEASE_RETRY_SECONDS
    try:
        response = await _impl.http_client.get(
            RELEASE_URL, headers={"Accept": "application/vnd.github+json"}, timeout=5.0
        )
        response.raise_for_status()
        release = response.json()
        match = re.fullmatch(r"rust-v([0-9]+\.[0-9]+\.[0-9]+)", str(release.get("tag_name", "")))
        if not match or release.get("draft") is not False or release.get("prerelease") is not False:
            return version
        version = match.group(1)
        with _conn() as db:
            db.execute(
                "INSERT INTO CodexClientRelease VALUES (1,?,?) "
                "ON CONFLICT(singleton) DO UPDATE SET version=excluded.version,checked_at=excluded.checked_at",
                (version, now),
            )
    except Exception:
        # Keep the last successfully resolved release across restarts.
        return _release_cache()[0]
    return version


def parse_models(data: Any) -> list[dict[str, Any]]:
    """Accept only a valid Codex models envelope, never a generic error object."""
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("Codex catalog is missing a models array")
    found = set()
    result = []
    for item in data["models"]:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug or slug in found or len(slug) > 160:
            continue
        if str(item.get("visibility") or "list").lower() in {"hide", "hidden"}:
            continue
        found.add(slug)
        from reasoning_policy import levels
        result.append({
            "slug": slug,
            "display_name": str(item.get("display_name") or slug)[:160],
            "is_default": bool(item.get("is_default")),
            **({"reasoning_efforts": levels(item["supported_reasoning_levels"])}
               if isinstance(item.get("supported_reasoning_levels"), list) else {}),
        })
    return result


def catalog_models(provider: str) -> list[dict[str, Any]]:
    try:
        with _conn() as db:
            info = db.execute(
                "SELECT updated_at FROM CodexCatalogs WHERE provider=?", (provider,)
            ).fetchone()
            if not info or not info["updated_at"] or time.time() - info["updated_at"] > CATALOG_STALE_SECONDS:
                return []
            rows = db.execute(
                "SELECT slug, display_name, is_default, reasoning_efforts FROM CodexModels "
                "WHERE provider=? ORDER BY position", (provider,)
            ).fetchall()
            result = []
            for row in rows:
                model = dict(row)
                raw = model.pop("reasoning_efforts")
                if raw:
                    model["reasoning_efforts"] = json.loads(raw)
                result.append(model)
            return result
    except Exception:
        return []


def all_codex_models() -> dict[str, list[dict[str, Any]]]:
    with _impl.config_lock:
        names = [
            str(p.get("name")) for p in _impl.config_data.get("providers", [])
            if isinstance(p, dict) and p.get("api_mode") == "codex_responses"
        ]
    return {name: catalog_models(name) for name in names}


def block_until(provider: str, model: str) -> float:
    now = time.time()
    try:
        with _conn() as db:
            row = db.execute(
                "SELECT MAX(until_at) AS until_at FROM CodexBlocks "
                "WHERE provider=? AND slug IN (?, '*') AND until_at>?",
                (provider, model, now),
            ).fetchone()
            return float(row["until_at"] or 0)
    except Exception:
        return 0


def _store_block(db, provider: str, model: str, reason: str, until_at: float, observed_at: float) -> None:
    db.execute(
        "INSERT INTO CodexBlocks(provider,slug,reason,until_at,observed_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(provider,slug) DO UPDATE SET reason=CASE "
        "WHEN excluded.reason='model_not_found' OR (CodexBlocks.reason!='model_not_found' "
        "AND excluded.until_at>=CodexBlocks.until_at) THEN excluded.reason "
        "ELSE CodexBlocks.reason END, "
        "until_at=MAX(CodexBlocks.until_at,excluded.until_at), "
        "observed_at=MAX(CodexBlocks.observed_at,excluded.observed_at)",
        (provider, model, reason, until_at, observed_at),
    )


def record_block(provider: str, model: str, reason: str, until_at: float) -> None:
    observed_at = time.time()
    if until_at <= observed_at:
        return
    with _conn() as db:
        _store_block(db, provider, model, reason, until_at, observed_at)


def _error_info(text: str) -> tuple[str, dict[str, Any]]:
    try:
        payload = json.loads(text)
        if not isinstance(payload, dict):
            return "", {}
        err = payload.get("error")
        if not isinstance(err, dict):
            err = {}
        return str(err.get("code") or err.get("type") or ""), err
    except (ValueError, TypeError):
        return "", {}


def _mark_auth_failure(endpoint: dict[str, Any]) -> bool:
    """Do not invalidate credentials replaced while the request was in flight."""
    name = str(endpoint.get("name") or "")
    token = str(endpoint.get("api_key") or endpoint.get("access_token") or "")
    with _impl.config_lock:
        live = _impl.find_provider(name)
        if (live and live.get("oauth") and live.get("api_mode") == "codex_responses"
                and str(live.get("api_key") or live.get("access_token") or "") == token):
            if not live.get("oauth_reauth_required"):
                _impl.mark_provider_reauth_required(
                    name, "Codex authentication failed (HTTP 401). Reauthenticate this profile."
                )
            return True
    return False


def note_error(endpoint: dict[str, Any], status_code: int, body: str) -> bool:
    """Return True only when a 400 is safely retryable on another account."""
    if endpoint.get("api_mode") != "codex_responses":
        return False
    name = str(endpoint.get("name") or "")
    model = str(endpoint.get("model") or "")
    code, err = _error_info(body)
    if status_code == 401:
        _mark_auth_failure(endpoint)
    if status_code == 400 and code == "model_not_found":
        record_block(name, model, "model_not_found", time.time() + REJECTED_MODEL_SECONDS)
        return True
    if status_code == 429:
        reset_at = err.get("resets_at") or err.get("reset_at")
        try:
            until = float(reset_at)
        except (ValueError, TypeError):
            until = 0
        now = time.time()
        known = math.isfinite(until) and now < until
        if not known:
            until = now + 60
        # Account's shared Codex window. Specific additional pools can still be
        # learned from the usage endpoint without claiming per-model guarantees.
        key = "*" if code == "usage_limit_reached" else model
        record_block(name, key, "quota_reset_known" if known else (code or "rate_limit"), until)
    return False


def note_success(endpoint: dict[str, Any]) -> None:
    if endpoint.get("api_mode") != "codex_responses":
        return
    with _conn() as db:
        db.execute(
            "DELETE FROM CodexBlocks WHERE provider=? AND slug=?",
            (endpoint.get("name"), endpoint.get("model")),
        )


def _model_candidates(name: str, *, include_blocked: bool = False, compute_resolver=None) -> list[dict[str, Any]]:
    # The inspection path shares resolution, but never rotates the pool or
    # initializes compute state. The production resolver keeps its default.
    if compute_resolver is None:
        from compute_plane import endpoints as compute_resolver
    with _impl.config_lock:
        providers = {
            str(p.get("name")): dict(p)
            for p in _impl.config_data.get("providers", [])
            if isinstance(p, dict) and p.get("name")
        }
        groups = dict(_impl.config_data.get("groups") or {})
    cached = all_codex_models()
    discovered = {key: {m["slug"] for m in models} for key, models in cached.items()}

    def endpoint(provider_name: str, model: str) -> list[dict[str, Any]]:
        p = providers.get(provider_name)
        if p is None:
            return []
        if p.get("api_mode") == "codex_responses":
            if model not in discovered.get(provider_name, set()) or (p.get("oauth") and not _impl.oauth_provider_connected(p)):
                return []
            if not include_blocked and block_until(provider_name, model) > time.time():
                return []
        target = _impl.provider_to_endpoint(p, model)
        catalog_entry = next((entry for entry in cached.get(provider_name, []) if entry["slug"] == model), {})
        if p.get("api_mode") == "codex_responses" and "reasoning_efforts" in catalog_entry:
            target["model_metadata"] = {
                **target["model_metadata"], "reasoning_efforts": catalog_entry["reasoning_efforts"]
            }
        return [target]

    def pool(model: str) -> list[dict[str, Any]]:
        return [
            item for p in providers.values()
            for item in endpoint(str(p["name"]), model)
            if p.get("api_mode") == "codex_responses"
        ]

    def codex_default() -> list[dict[str, Any]]:
        # Each account may have a different preferred default.
        out = []
        for provider, models in cached.items():
            if models:
                model = next((m["slug"] for m in models if m["is_default"]), models[0]["slug"])
                out.extend(endpoint(provider, model))
        return out

    def group(key: str, seen: set[str]) -> list[dict[str, Any]]:
        if key in seen:
            raise HTTPException(status_code=400, detail=f"Group cycle at {key}")
        setting = groups.get(key)
        if key == "codex" and not _impl.codex_group_has_explicit_members(key, setting):
            return codex_default()
        if not isinstance(setting, dict):
            # Dynamic discovered models can be used even before they appear
            # in config.yml, while legacy Codex lists cannot grant access.
            return pool(key)
        out = []
        for member in setting.get("members", []):
            if not isinstance(member, dict):
                continue
            if member.get("group"):
                out.extend(group(str(member["group"]), seen | {key}))
            elif member.get("provider") == "compute":
                out.extend(compute_resolver(str(member.get("model") or "")))
            elif member.get("provider"):
                out.extend(endpoint(str(member["provider"]), str(member.get("model") or "")))
        return out

    if name in groups or name == "codex":
        result = group(name, set())
    else:
        result = pool(name)
        for p in providers.values():
            if p.get("api_mode") != "codex_responses" and name in [str(m) for m in p.get("models", [])]:
                result.extend(endpoint(str(p["name"]), name))
    # Include healthy local compute nodes without bypassing Codex's
    # account-specific catalog and quota filters.
    result.extend(compute_resolver(name))
    # De-duplicate nested group aliases while preserving round robin.
    return list({(e["name"], e["model"]): e for e in result}.values())


def resolve_requested_model(name: str) -> list[dict[str, Any]]:
    result = _model_candidates(name)
    if not result:
        raise HTTPException(status_code=503, detail=f"No eligible provider for model '{name}' (catalog/usage/access)")
    return _impl.route_endpoints(name, result)


class CodexQuotaRetryResponse(JSONResponse):
    """The same immutable retry evidence is sent to the client and logged."""

    def __init__(self, *, delay: int, deadline: float, limit: str):
        retry_at = datetime.fromtimestamp(math.ceil(deadline), timezone.utc)
        self.retry_after_seconds = delay
        self.retry_at_utc = retry_at.isoformat(timespec="seconds")
        self.quota_limit = limit
        message = ("Codex quota exhausted for the requested model. "
                   f"Earliest retry: {retry_at:%Y-%m-%d %H:%M:%S} UTC.")
        super().__init__(
            {"error": {"message": message, "type": "rate_limit_error", "code": "rate_limit_exceeded",
                       "retry_after_seconds": delay, "retry_at_utc": self.retry_at_utc,
                       "quota_limit": limit}},
            status_code=429,
            headers={"Retry-After": str(delay)},
        )


def _quota_limit_at(db, accounts: set[str], deadline: float, now: float) -> str:
    """Identify a window only when the cached report supports that deadline."""
    kinds = set()
    for account in accounts:
        try:
            row = db.execute("SELECT payload,checked_at,error FROM CodexQuota WHERE provider=?", (account,)).fetchone()
            if not row or row["error"] or not 0 <= now - row["checked_at"] <= 3 * USAGE_REFRESH_SECONDS:
                return "unknown"
            payload = json.loads(row["payload"])
            matched = {w.get("window_seconds") for w in payload.get("windows", [])
                       if isinstance(w, dict) and w.get("remaining_percent") == 0
                       and isinstance(w.get("reset_at"), (int, float))
                       and abs(w["reset_at"] - deadline) < 1}
            if len(matched) != 1:
                return "unknown"
            kinds.update(matched)
        except (ValueError, TypeError, AttributeError):
            return "unknown"
    if len(kinds) != 1:
        return "unknown"
    return {18000: "five_hour", 604800: "weekly"}.get(next(iter(kinds)), "other")


def quota_retry_response(name: str, payload: dict[str, Any]) -> CodexQuotaRetryResponse | None:
    """Return a retry only if all matching routes are blocked by known Codex resets."""
    from reasoning_policy import get_override, read, supports
    if name == "local/auto":
        return None
    effort = get_override(read(_impl, name), payload)
    candidates = [e for e in _model_candidates(name, include_blocked=True)
                  if effort is None or supports(e, effort)]
    if not candidates or any(e.get("api_mode") != "codex_responses" for e in candidates):
        return None
    deadlines = []
    now = time.time()
    try:
        with _conn() as db:
            for endpoint in candidates:
                rows = db.execute(
                    "SELECT reason,until_at FROM CodexBlocks "
                    "WHERE provider=? AND slug IN (?, '*') AND until_at>?",
                    (endpoint["name"], endpoint["model"], now),
                ).fetchall()
                if not rows or any(row["reason"] != "quota_reset_known" for row in rows):
                    return None
                deadlines.append((max(row["until_at"] for row in rows), endpoint["name"]))
            deadline = min(until for until, _ in deadlines)
            accounts = {name for until, name in deadlines if until == deadline}
            try:
                limit = _quota_limit_at(db, accounts, deadline, now)
            except Exception:
                limit = "unknown"
    except Exception:
        return None
    delay = max(1, math.ceil(deadline - now))
    return CodexQuotaRetryResponse(delay=delay, deadline=deadline, limit=limit)


def provider_headers(endpoint: dict[str, Any]) -> dict[str, str]:
    headers = _original_headers(endpoint)
    if endpoint.get("api_mode") == "codex_responses":
        live = _impl.find_provider(str(endpoint.get("name") or ""))
        account_id = usage.codex_account_id(live or endpoint)
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        headers["originator"] = "codex_cli_rs"
    return headers


async def refresh_catalog(provider_name: str) -> None:
    p = _impl.find_provider(provider_name)
    if not p or p.get("api_mode") != "codex_responses" or _impl.http_client is None:
        return
    checked = time.time()
    client_version = active_client_version()
    etag = ""
    with _conn() as db:
        old = db.execute("SELECT etag,client_version FROM CodexCatalogs WHERE provider=?", (provider_name,)).fetchone()
        if old and old["client_version"] == client_version:
            etag = str(old["etag"] or "")
    try:
        endpoint = _impl.provider_to_endpoint(p)
        await _impl.ensure_provider_token(endpoint)
        headers = provider_headers(endpoint)
        headers["Accept"] = "application/json"
        if etag:
            headers["If-None-Match"] = etag
        base = str(p.get("url") or "").rstrip("/")
        parsed = urlparse(base)
        url = urlunparse(parsed._replace(path=parsed.path.rstrip("/") + "/models", query=""))
        response = await _impl.http_client.get(
            url, headers=headers, params={"client_version": client_version}, timeout=20.0
        )
        if response.status_code == 304:
            if not etag:
                raise ValueError("Unexpected not-modified response without a matching catalog")
            with _conn() as db:
                db.execute(
                    "UPDATE CodexCatalogs SET checked_at=?, updated_at=?, error=NULL WHERE provider=? AND client_version=? AND etag=?",
                    (checked, checked, provider_name, client_version, etag),
                )
            return
        if response.status_code == 401 and not _mark_auth_failure(endpoint):
            # A late rejection of old credentials must not poison a new login.
            return
        response.raise_for_status()
        models = parse_models(response.json())
        next_etag = response.headers.get("ETag") or ""
        with _conn() as db:
            db.execute(
                "INSERT INTO CodexCatalogs(provider,etag,checked_at,updated_at,error,client_version) "
                "VALUES (?,?,?,?,NULL,?) ON CONFLICT(provider) DO UPDATE SET "
                "etag=excluded.etag,checked_at=excluded.checked_at,updated_at=excluded.updated_at,"
                "error=NULL,client_version=excluded.client_version",
                (provider_name, next_etag, checked, checked, client_version),
            )
            db.execute("DELETE FROM CodexModels WHERE provider=?", (provider_name,))
            db.executemany(
                "INSERT INTO CodexModels(provider,slug,display_name,position,is_default,reasoning_efforts) "
                "VALUES (?,?,?,?,?,?)",
                [(provider_name, m["slug"], m["display_name"], i, int(m["is_default"]),
                  json.dumps(m["reasoning_efforts"]) if "reasoning_efforts" in m else None)
                 for i, m in enumerate(models)],
            )
            # An actual catalog change may make previously rejected models available.
            if etag != next_etag:
                db.execute(
                    "DELETE FROM CodexBlocks WHERE provider=? AND reason='model_not_found'",
                    (provider_name,),
                )
    except Exception as exc:
        # Never delete a previously successful catalog on transient failures.
        with _conn() as db:
            db.execute(
                "INSERT INTO CodexCatalogs(provider,checked_at,error) VALUES (?,?,?) "
                "ON CONFLICT(provider) DO UPDATE SET checked_at=excluded.checked_at,error=excluded.error",
                (provider_name, checked, f"{type(exc).__name__}: {str(exc)[:160]}"),
            )


def usage_payload(provider: str) -> dict[str, Any]:
    with _conn() as db:
        row = db.execute(
            "SELECT payload,checked_at,error FROM CodexQuota WHERE provider=?", (provider,)
        ).fetchone()
    if row:
        data = json.loads(row["payload"])
        data["usage_checked_at"] = row["checked_at"]
        data["usage_error"] = row["error"]
        return data
    return {"provider": provider, "plan_type": "unknown", "windows": [], "usage_error": "Not yet checked"}


def _usage_confirms_capacity(data: dict[str, Any]) -> bool:
    """An incomplete report does not override an inference 429."""
    if data.get("allowed") is not True or data.get("limit_reached") is not False:
        return False

    def has_capacity(windows: Any) -> bool:
        return isinstance(windows, list) and bool(windows) and all(
            isinstance(window, dict)
            and type(window.get("remaining_percent")) in (int, float)
            and 0 < window["remaining_percent"] <= 100
            for window in windows
        )

    additional = data.get("additional_rate_limits", [])
    return has_capacity(data.get("windows")) and isinstance(additional, list) and all(
        isinstance(pool, dict) and has_capacity(pool.get("windows")) for pool in additional
    )


async def refresh_usage(provider_name: str) -> None:
    # A fetch already in flight must not override a later inference 429 or poll.
    observed_at = time.time()
    try:
        data = await _original_usage_fetch(provider_name)
        now = time.time()
        quota_block = None
        if data.get("limit_reached"):
            windows = [w for w in data.get("windows", []) if isinstance(w, dict)]
            breached = [w for w in windows if (w.get("remaining_percent") is not None and w["remaining_percent"] <= 0)]
            resets = [float(w.get("reset_at") or 0) for w in (breached or windows)]
            future = [ts for ts in resets if math.isfinite(ts) and ts > now]
            if future:
                reason = "quota_reset_known" if breached and all(math.isfinite(ts) and ts > 0 for ts in resets) else "usage_limit_reached"
                quota_block = (reason, max(future))
        with _conn() as db:
            saved = db.execute(
                "INSERT INTO CodexQuota(provider,payload,checked_at,error) VALUES (?,?,?,NULL) "
                "ON CONFLICT(provider) DO UPDATE SET payload=excluded.payload,"
                "checked_at=excluded.checked_at,error=NULL "
                "WHERE excluded.checked_at>=CodexQuota.checked_at",
                (provider_name, json.dumps(data), observed_at),
            )
            if not saved.rowcount:
                return
            if quota_block:
                _store_block(db, provider_name, "*", *quota_block, observed_at)
            elif 0 <= now - observed_at <= USAGE_REFRESH_SECONDS and _usage_confirms_capacity(data):
                db.execute(
                    "DELETE FROM CodexBlocks WHERE provider=? AND slug='*' "
                    "AND reason IN ('quota_reset_known','usage_limit_reached') AND observed_at<?",
                    (provider_name, observed_at),
                )
    except Exception as exc:
        with _conn() as db:
            db.execute(
                "UPDATE CodexQuota SET error=? WHERE provider=? AND checked_at<=?",
                (f"{type(exc).__name__}: {str(exc)[:160]}", provider_name, observed_at),
            )


def account_view(provider_name: str) -> dict[str, Any]:
    result = usage_payload(provider_name)
    with _conn() as db:
        row = db.execute(
            "SELECT checked_at, updated_at, error, client_version FROM CodexCatalogs WHERE provider=?", (provider_name,)
        ).fetchone()
    result["catalog"] = {
        "checked_at": row["checked_at"] if row else None,
        "updated_at": row["updated_at"] if row else None,
        "error": row["error"] if row else "Discovery pending",
        "client_version": row["client_version"] if row else None,
    }
    with _conn() as db:
        active_blocks = {
            r["slug"]: dict(r)
            for r in db.execute(
                "SELECT slug,reason,until_at FROM CodexBlocks "
                "WHERE provider=? AND until_at>?", (provider_name, time.time())
            ).fetchall()
        }
    # A cached quota/catalog is historical data, never proof of a valid login.
    provider = _impl.find_provider(provider_name)
    catalog_error = str(result["catalog"].get("error") or "")
    # Recognize the legacy persisted httpx error as well as the live OAuth flag.
    # A fresh login clears the old catalog and quota via update_codex_profile.
    catalog_unauthorized = bool(re.match(r"HTTPStatusError: Client error ['\"]401(?:\s|['\"])", catalog_error))
    needs_reauth = bool(provider and provider.get("oauth") and
                        (not _impl.oauth_provider_connected(provider) or catalog_unauthorized))
    checked = result.get("usage_checked_at")
    if needs_reauth:
        account_status = "needs_reauth"
    elif not checked or not result.get("windows"):
        account_status = "usage_unavailable"
    elif result.get("usage_error") or time.time() - checked > 3 * USAGE_REFRESH_SECONDS:
        account_status = "usage_stale"
    elif result.get("limit_reached") or result.get("allowed") is False:
        account_status = "limit_reached"
    elif result.get("allowed") is True:
        account_status = "available"
    else:
        account_status = "usage_unavailable"
    result["account_status"] = account_status
    result["needs_reauth"] = needs_reauth
    result["models"] = []
    result["pricing_meta"] = codex_pricing.public_meta()
    result["benchmark_meta"] = codex_benchmarks.benchmark_metadata()
    for m in catalog_models(provider_name):
        block = active_blocks.get(m["slug"]) or active_blocks.get("*")
        result["models"].append({
            **m,
            "pricing": codex_pricing.price_for_model(m["slug"]),
            "benchmarks": codex_benchmarks.model_benchmarks(m["slug"]),
            "status": ("needs_reauth" if needs_reauth
                       else "unsupported" if block and block["reason"] == "model_not_found"
                       else "limited" if block else "available"),
            "available_after": block["until_at"] if block and not needs_reauth else None,
            "reason": "authentication_required" if needs_reauth else block["reason"] if block else None,
        })
    return result


async def cached_usage(provider_name: str) -> dict[str, Any]:
    return account_view(provider_name)


async def refresh_catalogs(names: list[str]) -> None:
    if names:
        await refresh_client_release()
        await asyncio.gather(*(refresh_catalog(n) for n in names), return_exceptions=True)


async def _model_loop() -> None:
    while True:
        await refresh_catalogs(list(all_codex_models()))
        await asyncio.sleep(MODEL_REFRESH_SECONDS)


async def _usage_loop() -> None:
    while True:
        names = list(all_codex_models())
        await asyncio.gather(*(refresh_usage(n) for n in names), return_exceptions=True)
        await asyncio.sleep(USAGE_REFRESH_SECONDS)


async def startup() -> None:
    global _model_task, _usage_task
    await _original_startup()
    init_schema()
    _model_task = asyncio.create_task(_model_loop())
    _usage_task = asyncio.create_task(_usage_loop())


async def shutdown() -> None:
    for task in (_model_task, _usage_task):
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    await _original_shutdown()


def providers_list() -> list[dict[str, Any]]:
    result = _original_provider_list()
    for p in result:
        if p.get("is_codex_oauth"):
            p["models"] = [m["slug"] for m in catalog_models(str(p.get("name")))]
    return result


async def listed_models(api_key_record: Any = Depends(lambda: None)) -> dict[str, Any]:
    # A real auth dependency is installed by the route replacement below.
    del api_key_record
    models = set()
    with _impl.config_lock:
        for p in _impl.config_data.get("providers", []):
            if isinstance(p, dict) and p.get("api_mode") != "codex_responses":
                models.update(str(m) for m in p.get("models", []))
        models.update(str(x) for x in _impl.config_data.get("model_profiles", {}))
        groups = list(_impl.config_data.get("groups", {}))
    for models_per_account in all_codex_models().values():
        models.update(m["slug"] for m in models_per_account)
    for group in groups:
        try:
            if resolve_requested_model(group):
                models.add(group)
        except HTTPException:
            pass

    # Full production entrypoint replaces main_impl's /v1/models endpoint
    # with this Codex-aware listing. Include the same connected, verified,
    # approved compute models that the Playground and request router expose.
    # Do not expose offline, unapproved, untested or revoked workers.
    from compute_catalog import CATALOG
    from compute_plane import endpoints as compute_endpoints
    local_available = False
    for mid in CATALOG:
        model_id = "local/" + mid
        if compute_endpoints(model_id):
            models.add(model_id)
            local_available = True
    if local_available:
        models.add("local/auto")

    return {"object": "list", "data": [
        {"id": m, "object": "model", "created": 0, "owned_by": "simple-aiproxy"}
        for m in sorted(models)
    ]}


def install(impl: Any) -> None:
    global _impl, _original_usage_fetch, _original_resolver, _original_headers
    global _original_provider_list, _original_startup, _original_shutdown
    _impl = impl
    _original_usage_fetch = usage.fetch_codex_usage
    _original_resolver = impl.resolve_requested_model
    _original_headers = impl.build_provider_headers
    _original_provider_list = impl.get_providers
    _original_startup = impl.startup
    _original_shutdown = impl.shutdown
    impl.resolve_requested_model = resolve_requested_model
    impl.build_provider_headers = provider_headers
    impl.get_providers = providers_list
    original_models_for_provider = impl.get_models_for_provider

    def models_for_provider(name: str) -> list[str]:
        provider = impl.find_provider(name)
        if provider and provider.get("api_mode") == "codex_responses":
            return [m["slug"] for m in catalog_models(name)]
        return original_models_for_provider(name)

    impl.get_models_for_provider = models_for_provider

    original_upsert = impl.upsert_codex_profile

    def update_codex_profile(name: str, *args: Any, **kwargs: Any) -> None:
        original_upsert(name, *args, **kwargs)
        # A re-login can change the ChatGPT identity under the same name.
        # Discard old identity-specific catalogs and quota windows.
        with _conn() as db:
            for table in ("CodexModels", "CodexCatalogs", "CodexQuota", "CodexBlocks"):
                db.execute(f"DELETE FROM {table} WHERE provider=?", (name,))
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(refresh_catalog(name))
            loop.create_task(refresh_usage(name))
        except RuntimeError:
            pass

    impl.upsert_codex_profile = update_codex_profile
    impl.codex_quota_retry_response = quota_retry_response
    impl.codex_note_error = note_error
    impl.codex_note_success = note_success
    usage.fetch_codex_usage = cached_usage
    # FastAPI records startup/shutdown callables when declared. Reassigning
    # module symbols does not replace those hooks; append separate hooks instead.
    @impl.app.on_event("startup")
    async def codex_registry_startup() -> None:
        global _model_task, _usage_task
        init_schema()
        _model_task = asyncio.create_task(_model_loop())
        _usage_task = asyncio.create_task(_usage_loop())

    @impl.app.on_event("shutdown")
    async def codex_registry_shutdown() -> None:
        for task in (_model_task, _usage_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass



    # Remove only the outdated static model-list route; preserve its authentication.
    from fastapi import Depends
    app = impl.app
    app.router.routes[:] = [
        r for r in app.router.routes
        if not (getattr(r, "path", None) == "/v1/models" and "GET" in (getattr(r, "methods", None) or set()))
    ]

    async def model_list(api_key_record: Any = Depends(impl.validate_api_key)):
        return await listed_models(api_key_record)
    app.add_api_route("/v1/models", model_list, methods=["GET"])

    @app.post("/admin/codex-usage/refresh", dependencies=[Depends(impl.verify_admin)])
    async def refresh_now() -> JSONResponse:
        names = list(all_codex_models())
        await refresh_catalogs(names)
        await asyncio.gather(*(refresh_usage(n) for n in names), return_exceptions=True)
        return JSONResponse({"ok": True, "profiles": len(names)})
