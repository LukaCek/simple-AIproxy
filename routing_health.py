"""Passive group validation. No requests, token refresh, route rotation or edits.

READY means a route is eligible from observed metadata, not a successful live
inference or a guarantee about a particular input. Privacy refers to Compute
worker consent; configured external providers follow their existing semantics.
"""
from __future__ import annotations

import asyncio
import copy
import os
import re
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlparse

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse

import routing_preferences as routing

INTERVAL = 60
MAX_DEPTH = 24
MAX_VISITS = 512
MAX_ISSUES = 32
MAX_CANDIDATES = 64
AUDIO_MODE = "openai_audio_transcriptions"
STATES = ("READY", "DEGRADED", "WAITING", "UNAVAILABLE", "INVALID", "UNKNOWN")
CHAT_MODES = {"openai_chat_completions", "openai_responses", "codex_responses"}
SUGGESTIONS = {
    "invalid_group": "Repair the group structure manually.",
    "empty_group": "Add a suitable member if this group is intended for use.",
    "invalid_strategy": "Choose a supported routing strategy.",
    "invalid_member": "Review the member type and model identifier.",
    "missing_group": "Review the nested group reference; use an existing group.",
    "group_cycle": "Remove the circular reference manually.",
    "graph_limit": "Reduce nesting or repeated group expansion.",
    "invalid_preferences": "Review the requested group's routing preferences.",
    "source_restricted": "Review the group's provider-selection policy.",
    "missing_provider": "Select an existing provider.",
    "model_not_advertised": "Review the provider's current advertised model list.",
    "catalog_unknown": "Wait for the existing catalog refresh or review the provider.",
    "catalog_stale": "Review the existing catalog refresh status.",
    "registry_stale": "Review the existing free-model registry refresh; do not change the group automatically.",
    "oauth_reauth_required": "Reconnect the account manually.",
    "credential_missing": "Review provider authentication; do not expose credentials.",
    "endpoint_invalid": "Review the configured provider endpoint.",
    "capability_mismatch": "Select a model/provider that supports this request type.",
    "local_model_missing": "Select a model that exists in the Compute catalog.",
    "local_model_disabled": "Review the existing Compute model policy.",
    "no_eligible_worker": "Review worker connectivity, model tests and placement.",
    "worker_telemetry_stale": "Wait for a fresh worker heartbeat.",
    "worker_busy": "Wait for the eligible worker; no group edit is needed.",
    "worker_draining": "Wait for worker maintenance to finish.",
    "worker_resource_blocked": "Review worker model tests, RAM and cooldowns.",
    "privacy_restricted": "Use an already trusted worker or review privacy consent manually.",
    "provider_cooldown": "Wait for the existing cooldown to expire.",
    "codex_model_blocked": "Review account/model quota and existing cooldown.",
    "resolver_unavailable": "Review proxy diagnostics; no provider was called.",
    "no_route": "Review the listed member diagnostics.",
    "snapshot_changed": "Configuration changed during inspection. Refresh for a consistent result.",
}
# Only identifier fields (never URL, credentials, exception text or prompts)
# leave this module, with the same conservative redaction as MCP metadata.
def label(value):
    from simpleai_mcp_tools import _read_safe
    text = _read_safe(value, 160)
    if "://" in text or re.search(r"(?i)\b(?:bearer\s+|eyJ[A-Za-z0-9_-]+\.)", text):
        return "[REDACTED]"
    return text


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def capabilities(metadata):
    raw = metadata.get("capabilities")
    allowed = ("chat", "text", "vision", "tools", "reasoning", "audio", "streaming")
    if isinstance(raw, list):
        return {k: True for k in allowed if k in raw}
    return {k: v for k, v in _mapping(raw).items() if k in allowed and type(v) is bool}


def issue(code, path, *, severity="warning", visibility=None):
    path = list(path)
    if len(path) > 8:
        path = path[:3] + ["…"] + path[-4:]
    item = {"code": code, "severity": severity, "path": [label(p) for p in path],
            "suggestion": SUGGESTIONS[code]}
    if visibility:
        item["visibility"] = visibility
    return item


def _fresh_catalog(core, provider):
    """Use the same catalog age bound as the actual Codex router."""
    import codex_registry as registry
    try:
        with core.get_db_connection() as db:
            row = db.execute("SELECT updated_at,error FROM CodexCatalogs WHERE provider=?",
                             (provider,)).fetchone()
        if row is None:
            return "unknown", set(), False
        unauthorized = bool(re.match(r"HTTPStatusError: Client error ['\"]401(?:\s|['\"])", str(row["error"] or "")))
        if not row["updated_at"]:
            return "unknown", set(), unauthorized
        if time.time() - row["updated_at"] > registry.CATALOG_STALE_SECONDS:
            return "stale", set(), unauthorized
        models = {m["slug"] for m in registry.catalog_models(provider)}
        return ("stale" if row["error"] else "fresh"), models, unauthorized
    except Exception:
        return "unknown", set(), False


def _group_status(rows, findings, fatal, queue_wait):
    if fatal:
        return "INVALID"
    states = [row["state"] for row in rows]
    if "ready" in states:
        # A privacy exclusion is expected, not a broken path in that profile.
        # Report it but do not degrade a working privacy-compliant group.
        degraded = any(f["severity"] in ("error", "warning") and f["code"] not in
                       ("privacy_restricted", "worker_busy", "source_restricted") for f in findings)
        return "DEGRADED" if degraded or any(s in ("unknown", "unavailable") for s in states) else "READY"
    if "waiting" in states and queue_wait > 0:
        return "WAITING"
    if "unknown" in states or any(f["code"] in ("catalog_unknown", "catalog_stale", "registry_stale", "resolver_unavailable",
                                                "worker_telemetry_stale") for f in findings):
        return "UNKNOWN"
    if any(f["code"] in ("invalid_group", "empty_group", "invalid_member", "missing_group", "missing_provider",
                         "local_model_missing", "invalid_strategy") for f in findings):
        return "INVALID"
    return "UNAVAILABLE"


class Validator:
    """One bounded inspection of configuration and live eligibility evidence."""

    def __init__(self, core, compute, config, *, catalog=None, resolve=None, compute_resolve=None):
        self.core, self.compute, self.config = core, compute, config
        self.groups = _mapping(config.get("groups"))
        self.stt = _mapping(config.get("transcription_groups"))
        self.providers = {p["name"]: p for p in _list(config.get("providers"))
                          if isinstance(p, dict) and isinstance(p.get("name"), str)}
        self.catalog = catalog or (lambda p: _fresh_catalog(core, p))
        self.catalog_cache = {}
        self.oauth_cache = {}
        self.compute_cache = {}
        self.compute_resolve = compute_resolve or (lambda model: compute.endpoints(model, inspect_only=True))
        self.resolve_override = resolve
        # A read-only copy; provider_cooldown_remaining prunes expired entries.
        with core.provider_cooldowns_lock:
            self.cooldowns = dict(core.provider_cooldowns)
        self.now = time.monotonic()
        # The publication date may be old even after a successful refresh.
        # The local cache file is replaced after every successful download.
        try:
            import free_model_registry as free
            self.registry_stale = time.time() - free.cache_path(core.BASE_DIR).stat().st_mtime > 3 * free.refresh_seconds()
        except (OSError, AttributeError, ValueError):
            self.registry_stale = True

    def catalog_for(self, provider):
        if provider not in self.catalog_cache:
            self.catalog_cache[provider] = self.catalog(provider)
        return self.catalog_cache[provider]

    def oauth_connected(self, provider):
        name = provider["name"]
        if name not in self.oauth_cache:
            self.oauth_cache[name] = self.core.oauth_provider_connected(provider)
            if provider.get("api_mode") == "codex_responses" and self.core.latest_provider_token_expired_error(name):
                self.oauth_cache[name] = False
        return self.oauth_cache[name]

    def compute_for(self, model):
        if model not in self.compute_cache:
            self.compute_cache[model] = self.compute_resolve(model)
        return self.compute_cache[model]

    def automatic_codex(self, name, group):
        return name == "codex" and not self.core.codex_group_has_explicit_members(name, group)

    def validate(self, name, kind):
        import codex_registry as registry
        import error_policy
        groups = self.stt if kind == "transcription" else self.groups
        findings = []
        fatal = False
        visits = 0
        # Fatal structural errors must never be treated as a healthy runtime path.
        def add(code, path, *, error=False, stop=False):
            nonlocal fatal
            fatal |= stop
            if len(findings) < MAX_ISSUES:
                findings.append(issue(code, path, severity="error" if error or stop else "warning"))

        def check_provider(provider, model, path):
            if provider == "compute":
                if kind != "chat":
                    add("capability_mismatch", path, error=True)
                elif not model.startswith("local/") or model[6:] not in self.compute.CATALOG:
                    add("local_model_missing", path, error=True)
                else:
                    try:
                        if not self.compute_for(model):
                            policy = self.compute._model_policy(initialize=False)
                            code = ("local_model_disabled" if policy["revision"] > 1 and
                                    model[6:] not in policy["models"] else "no_eligible_worker")
                            add(code, path, error=True)
                    except Exception:
                        add("resolver_unavailable", path)
                return
            p = self.providers.get(provider)
            if p is None:
                add("missing_provider", path, error=True)
                return
            mode = p.get("api_mode", "openai_chat_completions")
            if (kind == "transcription" and mode != AUDIO_MODE) or (kind == "chat" and mode not in CHAT_MODES):
                add("capability_mismatch", path, error=True)
            if p.get("oauth") and not self.oauth_connected(p):
                add("oauth_reauth_required", path, error=True)
            if p.get("managed_by") and self.registry_stale:
                add("registry_stale", path)
            if mode == "codex_responses":
                state, advertised, unauthorized = self.catalog_for(provider)
                if unauthorized:
                    add("oauth_reauth_required", path, error=True)
                if state != "fresh":
                    add("catalog_stale" if state == "stale" else "catalog_unknown", path)
                if model and model not in advertised and state == "fresh":
                    add("model_not_advertised", path, error=True)
                if registry._impl is self.core and registry.block_until(provider, model or "*") > time.time():
                    add("codex_model_blocked", path, error=True)
            elif model not in _list(p.get("models")):
                # Non-Codex explicit models may still be accepted upstream.
                add("model_not_advertised", path, error=kind == "transcription")
            metadata = _mapping(_mapping(p.get("model_metadata")).get(model))
            caps = capabilities(metadata)
            if kind == "chat" and caps.get("chat") is False:
                add("capability_mismatch", path, error=True)
            try:
                url = urlparse(str(p.get("url") or ""))
                valid_url = url.scheme in ("http", "https") and bool(url.netloc)
            except ValueError:
                valid_url = False
            if not valid_url:
                add("endpoint_invalid", path, error=True)
            env = p.get("api_key_env")
            if ((p.get("managed_by") or (kind == "transcription" and env))
                    and not (p.get("api_key") or p.get("access_token") or p.get("refresh_token")
                             or (kind == "transcription" and isinstance(env, str) and os.getenv(env)))):
                add("credential_missing", path, error=True)

        def walk(key, ancestors):
            nonlocal visits
            visits += 1
            path = (*ancestors, key)
            if visits > MAX_VISITS or len(path) > MAX_DEPTH:
                add("graph_limit", path, stop=True)
                return
            if key in ancestors:
                add("group_cycle", path, stop=True)
                return
            group = groups.get(key)
            if kind == "chat" and self.automatic_codex(key, group):
                # The legacy Codex alias selects each account's discovered default,
                # not the saved members list. Do not mark an automatic pool empty.
                codex = [p for p in self.providers.values() if p.get("api_mode") == "codex_responses"]
                if not codex:
                    add("missing_provider", path, error=True)
                for p in codex:
                    check_provider(p["name"], "", (*path, p["name"]))
                return
            if not isinstance(group, dict):
                add("missing_group" if key not in groups else "invalid_group", path,
                    error=True, stop=not ancestors)
                return
            if group.get("strategy", "fallback" if kind == "transcription" else "round_robin") not in ("round_robin", "fallback"):
                add("invalid_strategy", path, stop=not ancestors, error=True)
            members = group.get("members", [])
            if not isinstance(members, list):
                add("invalid_group", path, stop=True)
                return
            if not members:
                add("empty_group", path, stop=not ancestors, error=True)
            for member in members:
                visits += 1
                if visits > MAX_VISITS:
                    add("graph_limit", path, stop=True)
                    return
                if not isinstance(member, dict):
                    add("invalid_member", path, error=True)
                    continue
                nested = member.get("group")
                if isinstance(nested, str) and nested and not member.get("provider") and kind == "chat":
                    walk(nested, path)
                    if fatal:
                        return
                elif (not nested and isinstance(member.get("provider"), str) and member["provider"]
                      and isinstance(member.get("model"), str) and member["model"]):
                    check_provider(member["provider"], member["model"], (*path, member["provider"], member["model"]))
                else:
                    add("invalid_member", path, error=True)

        walk(name, ())
        preference = None
        if kind == "chat":
            try:
                preference = routing.get(self.config, name)
            except ValueError:
                add("invalid_preferences", (name,), stop=True)
        queue_wait = error_policy.queue_budget(preference, self.compute._wait_timeout(), name).limit if kind == "chat" else 0
        candidates = []
        if not fatal:
            try:
                if self.resolve_override is not None:
                    candidates = self.resolve_override(name, kind)
                elif kind == "transcription":
                    from audio_transcriptions import resolve_transcription_group
                    candidates = resolve_transcription_group(name, rotate=False) or []
                elif registry._impl is self.core:
                    candidates = registry._model_candidates(name, compute_resolver=self.compute_for)
                else:
                    # Base-only app in unit tests or an incomplete startup.
                    add("resolver_unavailable", (name,))
                if preference is not None and candidates:
                    before = candidates
                    try:
                        candidates = routing.apply(candidates, preference)
                    except HTTPException:
                        candidates = []
                    if len(candidates) < len(before):
                        add("source_restricted", (name,))
            except HTTPException as exc:
                if exc.status_code != 503 or kind != "transcription":
                    add("resolver_unavailable", (name,))
            except Exception:
                add("resolver_unavailable", (name,))
        # No raw endpoint dicts leave this function.
        result = {"name": label(name), "kind": kind, "queue_wait_seconds": queue_wait,
                  "issues": findings, "profiles": {}}
        for visibility in ("private", "public"):
            rows, profile_findings = [], []
            for endpoint in candidates:
                row, code = self.candidate(endpoint, kind, name, visibility)
                if row is not None:
                    rows.append(row)
                if code and len(profile_findings) < MAX_ISSUES:
                    profile_findings.append(issue(code, (name, endpoint.get("worker_name") or endpoint.get("name"), endpoint.get("model")),
                                                  severity="info" if code in ("privacy_restricted", "worker_busy") else "warning",
                                                  visibility=visibility))
            if not rows and not fatal and not findings and not profile_findings:
                profile_findings.append(issue("no_route", (name,), severity="error", visibility=visibility))
            state = _group_status(rows, findings + profile_findings, fatal, queue_wait)
            result["profiles"][visibility] = {"status": state,
                "ready": sum(r["state"] == "ready" for r in rows),
                "waiting": sum(r["state"] == "waiting" for r in rows),
                "unknown": sum(r["state"] == "unknown" for r in rows),
                "unavailable": sum(r["state"] == "unavailable" for r in rows),
                "candidates": rows[:MAX_CANDIDATES], "candidates_truncated": len(rows) > MAX_CANDIDATES, "issues": profile_findings}
        return result

    def candidate(self, endpoint, kind, name, visibility):
        provider = endpoint.get("name", "")
        model = endpoint.get("model", "")
        mode = endpoint.get("api_mode", "openai_chat_completions")
        row = {"provider": label(provider), "model": label(model), "source": "compute" if mode == "compute_worker" else "provider",
               "state": "ready", "capabilities": {}}
        def outcome(state, code):
            row["state"] = state
            return row, code
        if mode == "compute_worker":
            row["worker"] = label(endpoint.get("worker_name") or provider)
            if visibility == "private" and endpoint.get("allow_private") is not True:
                return None, "privacy_restricted"
            if kind != "chat":
                return outcome("unavailable", "capability_mismatch")
            conn = self.compute._connections.get(endpoint.get("node_id"))
            if conn is None or conn.closed:
                return outcome("unavailable", "no_eligible_worker")
            if self.now - conn.last_telemetry_at > 30:
                return outcome("unknown", "worker_telemetry_stale")
            if self.compute._worker_draining(conn):
                return outcome("waiting", "worker_draining")
            if self.compute._worker_blocked(conn, endpoint, self.now):
                return outcome("unavailable", "worker_resource_blocked")
            with self.compute._reservation_lock:
                busy = self.compute._node_reserved(endpoint["node_id"])
                active = self.compute._parallel_reservations.get(endpoint["node_id"], {})
                parallel_free = (busy and active and self.compute._parallel_ready(conn, model, self.now)
                    and len(active) < self.compute._effective_parallel_slots(conn, self.now)
                    and endpoint["node_id"] not in self.compute._reservations
                    and endpoint["node_id"] not in self.compute._prefetch_reservations
                    and endpoint["node_id"] not in self.compute._parallel_pending)
            if conn.maintenance_busy or (busy and not parallel_free) or (
                    endpoint.get("compute_metrics", {}).get("busy") and not parallel_free):
                return outcome("waiting", "worker_busy")
        else:
            p = self.providers.get(provider, {})
            if ((kind == "chat" and mode not in CHAT_MODES) or (kind == "transcription" and mode != AUDIO_MODE)):
                return outcome("unavailable", "capability_mismatch")
            if p.get("oauth") and not self.oauth_connected(p):
                return outcome("unavailable", "oauth_reauth_required")
            if mode == "codex_responses":
                status, advertised, unauthorized = self.catalog_for(provider)
                if unauthorized:
                    return outcome("unavailable", "oauth_reauth_required")
                if status != "fresh":
                    return outcome("unknown", "catalog_stale" if status == "stale" else "catalog_unknown")
                if model not in advertised:
                    return outcome("unavailable", "model_not_advertised")
            elif model not in _list(p.get("models")):
                return outcome("unknown", "model_not_advertised")
            if p.get("managed_by") and self.registry_stale:
                return outcome("unknown", "registry_stale")
            try:
                url = urlparse(str(p.get("url") or ""))
                if url.scheme not in ("http", "https") or not url.netloc:
                    return outcome("unavailable", "endpoint_invalid")
            except ValueError:
                return outcome("unavailable", "endpoint_invalid")
            env = p.get("api_key_env")
            if (p.get("managed_by") or (kind == "transcription" and env)) and not (
                    p.get("api_key") or p.get("access_token") or p.get("refresh_token")
                    or (kind == "transcription" and isinstance(env, str) and os.getenv(env))):
                return outcome("unavailable", "credential_missing")
            if kind == "chat":
                key = self.core.provider_cooldown_key(endpoint)
                if (self.cooldowns.get(key, 0) > self.now
                    or (name == "free-models" and self.cooldowns.get(
                        self.core.FREE_POOL_UNAVAILABLE_SCOPE + "::" + key, 0) > self.now)):
                    return outcome("unavailable", "provider_cooldown")
        meta = _mapping(endpoint.get("model_metadata"))
        if mode != "compute_worker":
            meta = {**_mapping(_mapping(self.providers.get(provider, {}).get("model_metadata")).get(model)), **meta}
        caps = capabilities(meta)
        row["capabilities"] = caps
        if type(meta.get("context_tokens")) is int and meta["context_tokens"] > 0:
            row["capabilities"]["context_tokens"] = meta["context_tokens"]
        if kind == "chat" and caps.get("chat") is False:
            return outcome("unavailable", "capability_mismatch")
        return row, None


def inspect(core, compute):
    with core.config_lock:
        config = copy.deepcopy(core.config_data)
    validator = Validator(core, compute, config)
    groups = []
    for kind, entries in (("chat", validator.groups), ("transcription", validator.stt)):
        for name in entries:
            if not isinstance(name, str):
                continue
            try:
                groups.append(validator.validate(name, kind))
            except Exception:
                # Never leak exception strings or make /health depend on diagnostics.
                groups.append({"name": label(name), "kind": kind, "queue_wait_seconds": None,
                    "issues": [issue("resolver_unavailable", (name,))],
                    "profiles": {v: {"status": "UNKNOWN", "ready": 0, "waiting": 0, "unknown": 0,
                                    "unavailable": 0, "candidates": [], "issues": []}
                                 for v in ("private", "public")}})
    with core.config_lock:
        changed = core.config_data != config
    if changed:
        # Never combine configuration from two revisions into a READY result.
        for group in groups:
            group["issues"] = [issue("snapshot_changed", (group["name"],))]
            group["profiles"] = {v: {"status": "UNKNOWN", "ready": 0, "waiting": 0,
                                    "unknown": 0, "unavailable": 0, "candidates": [], "issues": []}
                                 for v in ("private", "public")}
    return {"mode": "observe_only", "generated_at": datetime.now(UTC).isoformat(),
            "refresh_seconds": INTERVAL, "groups": groups,
            "notes": ["Eligibility from existing metadata, not a live inference test.",
                      "Private/public only controls Compute worker consent; configured cloud routes are unchanged.",
                      "Capabilities are known metadata; absence is unknown. A particular request may still fail preflight."]}


_service = None


class HealthService:
    def __init__(self, core, compute):
        self.core, self.compute = core, compute
        self.latest = None
        self.task = None
        self.stop_event = None
        self.lock = threading.Lock()

    def capture(self):
        with self.lock:
            self.latest = inspect(self.core, self.compute)
            return self.latest

    async def refresh(self):
        return await asyncio.to_thread(self.capture)

    async def loop(self):
        while not self.stop_event.is_set():
            try:
                await self.refresh()
            except Exception:
                self.latest = None
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=INTERVAL)
            except TimeoutError:
                pass

    async def start(self):
        if self.task is None:
            self.stop_event = asyncio.Event()
            self.task = asyncio.create_task(self.loop())

    async def stop(self):
        if self.task is not None:
            self.stop_event.set()
            await self.task
            self.task = None
        self.latest = None


def summary():
    """The periodic snapshot is observational, never an application health gate."""
    latest = _service.latest if _service is not None else None
    if not latest:
        return {"status": "UNKNOWN", "mode": "observe_only"}
    counts = {v: {s: 0 for s in STATES} for v in ("private", "public")}
    for g in latest["groups"]:
        for v, profile_counts in counts.items():
            profile_counts[g["profiles"][v]["status"]] += 1
    age = (datetime.now(UTC) - datetime.fromisoformat(latest["generated_at"])).total_seconds()
    return {"status": "UNKNOWN" if age > 2 * INTERVAL else "ok",
            "mode": "observe_only", "generated_at": latest["generated_at"],
            "group_count": len(latest["groups"]), "profiles": counts,
            "groups": [{"name": g["name"], "kind": g["kind"],
                        "private": g["profiles"]["private"]["status"],
                        "public": g["profiles"]["public"]["status"]}
                       for g in latest["groups"][:100]]}


async def read(core, compute):
    # Fresh on access, including config/worker changes, no stale cached success.
    if _service is not None and _service.core is core:
        return await _service.refresh()
    return await asyncio.to_thread(inspect, core, compute)


def install(core, compute):
    global _service
    if _service is not None:
        return
    _service = HealthService(core, compute)
    core.app.router.on_startup.append(_service.start)
    core.app.router.on_shutdown.append(_service.stop)

    @core.app.get("/admin/api/routing-health", dependencies=[Depends(core.verify_admin)])
    async def group_health():
        return JSONResponse(await read(core, compute), headers={"Cache-Control": "no-store"})
