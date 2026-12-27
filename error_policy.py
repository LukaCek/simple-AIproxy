"""Shared request failure taxonomy and conservative replay policy.

No DB migration and no routing configuration changes. Only locally produced
Diagnostic instances are written with the versioned metadata prefix. Upstream
messages are never used as instructions to retry an ambiguous execution.
"""
from __future__ import annotations

import json
import httpx

PREFIX = "aiproxy-error/v1 "
MESSAGES = {
    "context_length_exceeded": "Estimated request exceeds the model context window",
    "request_token_limit_exceeded": "Estimated request exceeds the provider token limit",
    "worker_busy": "Compatible worker is busy",
    "worker_offline": "No compatible worker is online",
    "queue_timeout": "Compute queue wait expired",
    "queue_full": "Compute queue is full",
    "worker_unavailable": "No eligible compute worker",
    "provider_cooldown": "Provider is temporarily in cooldown",
    "rate_limit_exceeded": "Provider rate limit reached",
    "quota_exhausted": "Provider quota exhausted",
    "provider_auth_failed": "Provider authentication or authorization failed",
    "model_unavailable": "Provider model is unavailable",
    "unsupported_feature": "No eligible provider supports reasoning effort or requested feature",
    "privacy_restricted": "Worker is not trusted for private requests",
    "network_error": "Connection could not be established",
    "execution_uncertain": "Execution may have started; not retried",
    "invalid_provider_response": "Provider returned an invalid response; not retried",
    "stream_interrupted": "Response stream was interrupted",
    "client_cancelled": "Client cancelled the request",
    "internal_error": "Proxy could not complete the request",
    "invalid_request": "Provider rejected request parameters",
    "provider_unavailable": "Provider unavailable",
}
# Only typed error codes from an explicit *rejection* response qualify.
OVERLOAD_CODES = frozenset({"overloaded_error", "server_overloaded", "service_overloaded"})
AMBIGUOUS_HTTP = frozenset({408, 500, 502, 503, 504})
SAFE_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
MODEL_CODES = frozenset({"model_not_found","model_not_available","model_not_supported","unknown_model"})
CONTEXT_CODES = frozenset({"context_length_exceeded","context_window_exceeded","max_tokens_exceeded"})
QUOTA_CODES = frozenset({"insufficient_quota","quota_exhausted","quota_exceeded","usage_limit_reached"})

class Diagnostic(str):
    """Readable public message plus fixed code and optional safe numeric metadata."""
    def __new__(cls, code, **numbers):
        if code not in MESSAGES:
            raise ValueError("Invalid error code")
        safe = {k:v for k,v in numbers.items()
                if k in {"estimated_tokens","limit_tokens","upstream_status"}
                and type(v) is int and 0 <= v <= 10**12}
        msg = MESSAGES[code]
        if "estimated_tokens" in safe and "limit_tokens" in safe:
            msg += f" ({safe['estimated_tokens']} estimated tokens; limit {safe['limit_tokens']})"
        result = super().__new__(cls, msg)
        result.code, result.numbers = code, safe
        return result

    def metadata(self):
        return {"code": self.code, **self.numbers}

def persist(error):
    if isinstance(error, Diagnostic):
        return PREFIX + json.dumps(error.metadata(), separators=(",",":")) + " | " + str(error)
    return error

def stored(value):
    """Read only fixed codes/numeric metadata; never expose embedded text."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return None
    try:
        raw = json.loads(value[len(PREFIX):].split(" | ",1)[0])
        if not isinstance(raw,dict):
            return None
        return Diagnostic(raw["code"], **{k:v for k,v in raw.items() if k != "code"})
    except (ValueError, KeyError, TypeError, RecursionError):
        return None

def upstream_code(body):
    if not isinstance(body,(str,bytes,bytearray)) or len(body)>65536:
        return ""
    try:
        data=json.loads(body)
        err=data.get("error") if isinstance(data,dict) else None
        code=(err.get("code") or err.get("type")) if isinstance(err,dict) else None
        return code if isinstance(code,str) else ""
    except (ValueError,TypeError,RecursionError):
        return ""

def ambiguous_status(status, body):
    return status in AMBIGUOUS_HTTP and not (status == 503 and upstream_code(body) in OVERLOAD_CODES)

def safe_connect(exc, received_response=False):
    return not received_response and isinstance(exc, SAFE_CONNECT_ERRORS)

def transport(exc, received_response=False):
    return Diagnostic("network_error" if safe_connect(exc,received_response) else "execution_uncertain")

def queue(reason):
    return Diagnostic({"full":"queue_full","wait_timeout":"queue_timeout",
                       "predicted_wait_exceeded":"queue_timeout","no_online_worker":"worker_offline",
                       "connection_changed":"worker_unavailable"}.get(reason,"worker_unavailable"))

def status_diagnostic(status, body):
    code = upstream_code(body)
    if status in {401,403}: return Diagnostic("provider_auth_failed",upstream_status=status)
    if status == 429:
        return Diagnostic("quota_exhausted" if code in QUOTA_CODES else "rate_limit_exceeded",upstream_status=status)
    if status in {400,404,410,413,422}:
        if code in CONTEXT_CODES: return Diagnostic("context_length_exceeded",upstream_status=status)
        if code in MODEL_CODES or status == 410: return Diagnostic("model_unavailable",upstream_status=status)
        return Diagnostic("invalid_request",upstream_status=status)
    if ambiguous_status(status,body): return Diagnostic("execution_uncertain",upstream_status=status)
    if status == 503: return Diagnostic("provider_unavailable",upstream_status=status)
    return None

def attempt_diagnostic(action, status, error):
    if isinstance(error,Diagnostic): return error
    fixed={"privacy_skip":"privacy_restricted","reasoning_skip":"unsupported_feature",
           "cooldown_skip":"provider_cooldown","stream_error":"stream_interrupted",
           "stream_cancelled":"client_cancelled","uncertain_no_retry":"execution_uncertain",
           "invalid_response":"invalid_provider_response"}
    if action in fixed: return Diagnostic(fixed[action])
    if action in {"fallback","returned_error","retry_sanitized"}:
        return status_diagnostic(status,error)
    return None

def aggregate_preflight(errors, attempts):
    # Only when every candidate was rejected by the same typed preflight rule.
    if not errors or len(errors)!=attempts or not all(isinstance(e,Diagnostic) for e in errors) or len({e.code for e in errors})!=1:
        return None
    return max(errors,key=lambda e:e.numbers.get("limit_tokens",0))

def public_status(diagnostic):
    return 400 if diagnostic.code=="context_length_exceeded" else 413

def queue_budget(preference, global_wait, requested_model):
    """Reuse the existing scheduler budget without changing worker release files."""
    import routing_preferences as routing
    effective = preference if preference is not None else routing.Preferences()
    return routing.QueueBudget(effective, routing.MAX_WAIT if requested_model == "hermes-main" else global_wait)


class InvalidProviderResponse(Exception):
    pass

def chat_json(body):
    try:
        data=json.loads(body)
    except (ValueError,TypeError,RecursionError) as exc:
        raise InvalidProviderResponse from exc
    if not isinstance(data,dict) or data.get("error") or not isinstance(data.get("choices"),list) or not data["choices"]:
        raise InvalidProviderResponse
    if not all(isinstance(c,dict) and isinstance(c.get("message"),dict) for c in data["choices"]):
        raise InvalidProviderResponse
    return data

def responses_json(body):
    try:
        data=json.loads(body)
    except (ValueError,TypeError,RecursionError) as exc:
        raise InvalidProviderResponse from exc
    if (not isinstance(data,dict) or data.get("error") or data.get("status") in {"failed","cancelled","in_progress"}
            or not (isinstance(data.get("output"),list) or isinstance(data.get("output_text"),str))):
        raise InvalidProviderResponse
    return data

def transcription(body, fmt):
    fmt=fmt or "json"
    try:
        if fmt in {"json","verbose_json","diarized_json"}:
            data=json.loads(body)
            if not isinstance(data,dict) or data.get("error") or not isinstance(data.get("text"),str):
                raise InvalidProviderResponse
        else:
            body.decode("utf-8")
            if body.lstrip().lower().startswith((b"<html",b"<!doctype html")):
                raise InvalidProviderResponse
    except (ValueError,UnicodeError,TypeError,RecursionError) as exc:
        raise InvalidProviderResponse from exc

class SSECompletion:
    """Bounded, incremental terminal-marker check for Chat or Responses SSE."""
    def __init__(self, mode):
        self.mode=mode
        self.buffer=b""
        self.done=False
        self.failed=False

    def feed(self, chunk):
        self.buffer+=chunk
        while b"\n" in self.buffer:
            line,self.buffer=self.buffer.split(b"\n",1)
            if line.startswith(b"data:"):
                value=line[5:].strip()
                if value==b"[DONE]" and self.mode=="chat": self.done=True
                elif value:
                    try:
                        data=json.loads(value)
                    except (ValueError,RecursionError):
                        continue
                    if not isinstance(data,dict): continue
                    typ=data.get("type")
                    if self.mode=="responses" and typ in ("response.completed","response.incomplete"):
                        self.done=True
                    if data.get("error") or typ in ("error","response.failed"):
                        self.failed=True
        if len(self.buffer)>2*1024*1024:
            raise InvalidProviderResponse

    def finish(self):
        if self.buffer: self.feed(b"\n")
        if not self.done or self.failed: raise InvalidProviderResponse
