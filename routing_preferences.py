"""Opt-in provider selection and worker admission policy for a requested group.

No new provider or model is discovered here. Existing resolution, OAuth,
privacy, preflight, cooldown, and post-dispatch no-retry rules remain authoritative.
Adaptive quality/health/quota ranking is still shadow-only.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
import time

from fastapi import HTTPException

KEY = "routing_preferences"
PROFILES = ("balanced", "fastest", "reliable", "quota_saver")
SOURCES = ("any", "prefer_workers", "worker_only", "cloud_only")
MAX_WAIT = 600


@dataclass(frozen=True)
class Preferences:
    profile: str = "balanced"
    provider_selection: str = "any"
    max_queue_wait_seconds: int | None = None
    allow_prefetch: bool | None = None

    @property
    def queue_wait(self) -> int | None:
        if self.max_queue_wait_seconds is not None:
            return self.max_queue_wait_seconds
        return 0 if self.profile == "fastest" else None

    @property
    def prefetch(self) -> bool:
        if self.queue_wait == 0:
            return False
        if self.allow_prefetch is not None:
            return self.allow_prefetch
        return self.profile != "fastest"

    def public(self):
        return {**asdict(self), "effective_queue_wait_seconds": self.queue_wait,
                "effective_allow_prefetch": self.prefetch,
                "profile_ranking": "shadow",
                "scope": "requested_group"}


def parse(value):
    """Reject malformed/unknown policy fields; never silently broaden access."""
    if not isinstance(value, dict):
        raise ValueError("Routing preferences must be an object")
    if set(value) - {"profile", "provider_selection", "max_queue_wait_seconds", "allow_prefetch"}:
        raise ValueError("Unknown routing preference field")
    profile = value.get("profile", "balanced")
    source = value.get("provider_selection", "any")
    wait = value.get("max_queue_wait_seconds")
    prefetch = value.get("allow_prefetch")
    if profile not in PROFILES:
        raise ValueError("Invalid routing profile")
    if source not in SOURCES:
        raise ValueError("Invalid provider selection")
    if wait is not None and (type(wait) is not int or not 0 <= wait <= MAX_WAIT):
        raise ValueError("Queue wait must be an integer from 0 to 600 or null")
    if prefetch is not None and type(prefetch) is not bool:
        raise ValueError("Allow prefetch must be boolean or null")
    return Preferences(profile, source, wait, prefetch)


def validate_config(config):
    if not isinstance(config, dict):
        raise ValueError("Configuration must be an object")
    if KEY not in config:
        return
    entries = config[KEY]
    if not isinstance(entries, dict):
        raise ValueError("routing_preferences must map group names to policies")
    for group, value in entries.items():
        if not isinstance(group, str) or not group or group == "local/auto":
            raise ValueError("Invalid routing preferences group")
        parse(value)


def get(config, group):
    # A model ID or legacy background profile is not implicitly a group.
    groups = config.get("groups", {})
    if not isinstance(groups, dict) or not isinstance(groups.get(group), dict) or group == "local/auto":
        return None
    entries = config.get(KEY, {})
    if not isinstance(entries, dict):
        raise ValueError("Invalid routing preferences configuration")
    return parse(entries[group]) if group in entries else None


def for_request(core, group):
    with core.config_lock:
        try:
            return get(core.config_data, group)
        except ValueError as exc:
            raise HTTPException(503, "Invalid routing preferences for requested group") from exc


def describe(config, group):
    try:
        value = get(config, group)
    except ValueError:
        return {"error": "Invalid routing preferences; requests fail closed"}
    return value.public() if value is not None else None


def status(core):
    with core.config_lock:
        groups = core.config_data.get("groups", {})
        enabled = invalid = 0
        for group in groups if isinstance(groups, dict) else ():
            try:
                enabled += get(core.config_data, group) is not None
            except ValueError:
                invalid += 1
        return {"enabled_groups": enabled, "invalid_groups": invalid,
                "default": "legacy", "profile_ranking": "shadow"}


def store(core, group, value):
    """Independent policy edit. Managed free-model overlays cannot erase it."""
    if not isinstance(group, str) or not 1 <= len(group) <= 160 or group == "local/auto":
        raise HTTPException(400, "Invalid group name")
    try:
        parsed = parse(value) if value is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with core.config_lock:
        groups = core.config_data.get("groups", {})
        if not isinstance(groups, dict) or not isinstance(groups.get(group), dict):
            raise HTTPException(404, "Group not found")
        updated = copy.deepcopy(core.config_data)
        entries = updated.get(KEY, {})
        if not isinstance(entries, dict):
            raise HTTPException(400, "Repair invalid routing preferences in Config Editor")
        if parsed is None:
            entries.pop(group, None)
        else:
            entries[group] = asdict(parsed)
        if entries:
            updated[KEY] = entries
        else:
            updated.pop(KEY, None)
        core.save_config(updated)
    return {"group": group, "routing_preferences": parsed.public() if parsed else None}


def move_or_remove(config, old, new=None):
    """Group edits keep independent preferences; deleting clears stale policy."""
    entries = config.get(KEY)
    if not isinstance(entries, dict) or old not in entries:
        return
    value = entries.pop(old)
    if new is not None:
        entries[new] = value
    if not entries:
        config.pop(KEY, None)


def worker(endpoint):
    return endpoint.get("api_mode") == "compute_worker"


def apply(endpoints, preference):
    """Stable partition/filter of already-resolved candidates, never expansion."""
    if preference is None:
        return endpoints
    source = preference.provider_selection
    local = [e for e in endpoints if worker(e)]
    api = [e for e in endpoints if not worker(e)]
    if source == "worker_only":
        result = local
    elif source == "cloud_only":
        result = api
    elif source == "prefer_workers":
        result = local + api
    elif preference.profile == "fastest":
        # Conservative API-first rule, not a measured latency claim.
        # Explicit provider selection takes precedence over this hint.
        result = api + local
    else:
        result = endpoints
    if not result:
        raise HTTPException(503, "No eligible provider matches group routing preferences")
    return result


class QueueBudget:
    """One bounded admission wait budget across worker pools in a request."""
    def __init__(self, preference, global_wait, requested_model=None):
        self.preference = preference
        # The approved Hermes local route gets a single ten-minute admission
        # budget, without mutating its group or relaxing any explicit restriction.
        default_limit = MAX_WAIT if requested_model == "hermes-main" else global_wait
        self.legacy = preference is None and requested_model is None
        self.limit = (preference.queue_wait if preference is not None and preference.queue_wait is not None
                      else default_limit)
        self.deadline = None

    def options(self):
        if self.legacy:
            return {}
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + self.limit
        remaining = min(float(self.limit), max(0.0, self.deadline - now))
        return {"queue_timeout": remaining,
                "allow_prefetch": (self.preference is None or self.preference.prefetch) and remaining > 0}
