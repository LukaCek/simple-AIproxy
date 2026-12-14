"""Group-level reasoning controls; never infer support from model IDs."""

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
MODES = ("passthrough", "default", "force")


def clean(value):
    return value if isinstance(value, str) and value in EFFORTS else None


def requested(payload):
    native = payload.get("reasoning")
    effort = native.get("effort") if isinstance(native, dict) else None
    if not isinstance(effort, str) or not effort.strip():
        effort = payload.get("reasoning_effort")
    return clean(effort.strip()) if isinstance(effort, str) else None


def normalize(mode, effort):
    if mode not in MODES:
        raise ValueError("Invalid reasoning policy mode")
    if mode == "passthrough":
        return None
    if not clean(effort):
        raise ValueError("Choose a supported reasoning effort")
    return {"mode": mode, "effort": effort}


def validate(config):
    groups = config.get("groups")
    if not isinstance(groups, dict):
        return
    for group in groups.values():
        policy = group.get("reasoning_policy") if isinstance(group, dict) else None
        if policy is not None:
            if not isinstance(policy, dict) or set(policy).difference(("mode", "effort")):
                raise ValueError("Invalid group reasoning policy")
            normalize(policy.get("mode"), policy.get("effort"))


def read(core, name):
    with core.config_lock:
        group = (core.config_data.get("groups") or {}).get(name)
        return dict(group.get("reasoning_policy") or {}) if isinstance(group, dict) else {}


def get_override(policy, payload):
    if policy.get("mode") == "force":
        return clean(policy.get("effort"))
    if policy.get("mode") == "default":
        native = payload.get("reasoning")
        if payload.get("reasoning_effort") is not None or (
            isinstance(native, dict) and native.get("effort") is not None
        ) or any(key in payload for key in ("think", "chat_template_kwargs",
                    "thinking_budget_tokens", "reasoning_budget_tokens")):
            return None
        return clean(policy.get("effort"))
    return None


def levels(entry):
    if not isinstance(entry, list):
        return []
    accepted = {clean(value.get("effort") if isinstance(value, dict) else value) for value in entry}
    return [effort for effort in EFFORTS if effort in accepted]


def supports(endpoint, value):
    meta = endpoint.get("model_metadata") or {}
    return value in levels(meta.get("reasoning_efforts"))


def apply(payload, value):
    """Produce canonical client JSON for the chosen supported endpoint."""
    out = dict(payload)
    # Do not let conflicting client controls undo a forced effort.
    for key in ("think", "thinking_budget_tokens", "reasoning_budget_tokens"):
        out.pop(key, None)
    if isinstance(out.get("chat_template_kwargs"), dict):
        out["chat_template_kwargs"] = {
            k: v for k, v in out["chat_template_kwargs"].items() if k != "enable_thinking"
        }
    native = out.get("reasoning")
    if isinstance(native, dict):
        native = {k: v for k, v in native.items() if k != "effort"}
        if native:
            out["reasoning"] = native
        else:
            out.pop("reasoning", None)
    out["reasoning_effort"] = value
    return out


ATTEMPT_FIELDS = ("requested_reasoning_effort", "sent_reasoning_effort", "reasoning_tokens")


def log_columns(table="Logs"):
    # The per-attempt table is authoritative even when a group falls back.
    lookup = (
        " FROM ProviderAttempts AS rs WHERE rs.request_id = " + table + ".request_id"
    )
    selected = (
        " AND rs.provider_name = " + table + ".provider_name"
        + " AND rs.provider_model = " + table + ".provider_model"
    )
    return (
        "(SELECT rs.requested_reasoning_effort" + lookup +
        " ORDER BY rs.attempt_no LIMIT 1) AS requested_reasoning_effort, "
        "(SELECT rs.sent_reasoning_effort" + lookup + selected +
        " ORDER BY rs.attempt_no DESC LIMIT 1) AS sent_reasoning_effort, "
        "(SELECT rs.reasoning_tokens" + lookup + selected +
        " ORDER BY rs.attempt_no DESC LIMIT 1) AS reasoning_tokens"
    )


def token_count(ticket):
    usage = ticket.reader.finish() if ticket is not None else None
    return usage.get("reasoning_tokens") if usage is not None else None


def observe_dispatch(request, request_id, effort=None, *, status=None):
    """Expose only allowlisted per-request evidence to an opted-in caller."""
    headers = getattr(request, "headers", {})
    state = getattr(request, "state", None)
    if state is None or headers.get("x-simpleai-diagnostics") != "reasoning":
        return
    state.reasoning_request_id = request_id
    state.reasoning_sent_effort = (
        clean(effort) if status == 200 else None
    )
