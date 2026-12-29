"""True streaming adapter for Responses/Codex providers.

The base proxy historically buffered the complete Responses API body and only
then converted it to Chat Completions SSE. Long Codex generations therefore
looked idle to clients and reverse proxies. This extension replaces the public
streaming chat-completions path while keeping non-streaming/background requests
on the original implementation.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from datetime import datetime
from typing import Any, AsyncIterator, Callable, Optional

import httpx
import error_policy
from fastapi import BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile, status
from urllib.parse import quote, urlparse
from fastapi.responses import Response, StreamingResponse

# Apply the existing payload, text-SSE, tool-call, and selectable-model patches
# before installing the replacement route.
import runtime_entrypoint as _runtime  # noqa: F401
import codex_entrypoint as _codex
import main_impl as _impl

app = _codex.app

if not hasattr(_impl, "_responses_streaming_original_chat_completions"):
    _impl._responses_streaming_original_chat_completions = _impl.chat_completions
_original_chat_completions = _impl._responses_streaming_original_chat_completions

_FALLBACK_STATUSES = {401, 403, 408, 409, 413, 425, 429, 500, 502, 503, 504}


def _chat_chunk(
    model: str,
    chunk_id: str,
    created: int,
    delta: dict[str, Any],
    finish_reason: Optional[str] = None,
) -> bytes:
    payload = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _sse_event(raw_event: str) -> tuple[str, Optional[dict[str, Any]]]:
    event_name = ""
    data_lines: list[str] = []
    for raw_line in raw_event.splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if not data_lines:
        return event_name, None
    data_text = "\n".join(data_lines).strip()
    if not data_text or data_text == "[DONE]":
        return event_name, None
    try:
        value = json.loads(data_text)
    except json.JSONDecodeError:
        return event_name, None
    return event_name, value if isinstance(value, dict) else None


def _pop_sse_events(buffer: str) -> tuple[list[str], str]:
    events: list[str] = []
    while True:
        lf = buffer.find("\n\n")
        crlf = buffer.find("\r\n\r\n")
        delimiters = [(lf, 2), (crlf, 4)]
        delimiters = [(index, size) for index, size in delimiters if index >= 0]
        if not delimiters:
            break
        index, size = min(delimiters, key=lambda item: item[0])
        events.append(buffer[:index])
        buffer = buffer[index + size :]
    return events, buffer


def _content_part_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "value", "delta"):
            text = value.get(key)
            if isinstance(text, str):
                return text
    return ""


async def responses_to_chat_sse(
    response: httpx.Response,
    model: str,
    *,
    heartbeat_seconds: float = 15.0,
    on_first: Optional[Callable[[], None]] = None,
    on_upstream_bytes: Optional[Callable[[bytes], None]] = None,
    on_text: Optional[Callable[[str], None]] = None,
    show_playground_reasoning: bool = False,
) -> AsyncIterator[bytes]:
    """Translate Responses SSE to Chat Completions SSE incrementally.

    The assistant-role chunk is emitted as soon as upstream response headers are
    available. If the Responses stream is silent while the model is reasoning,
    SSE comments are emitted periodically without cancelling the in-flight read.
    These comments are ignored by OpenAI-compatible clients but keep reverse
    proxies from treating the connection as idle.
    """

    chunk_id = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    if on_first is not None:
        on_first()
    yield _chat_chunk(model, chunk_id, created, {"role": "assistant"})

    text_buffer = ""
    completion = error_policy.SSECompletion("responses")
    tool_states: dict[str, dict[str, Any]] = {}
    next_tool_index = 0
    saw_tool_call = False
    terminal_reason = None
    upstream_iter = response.aiter_bytes().__aiter__()
    pending: Optional[asyncio.Task[bytes]] = asyncio.create_task(anext(upstream_iter))

    def tool_key(event: dict[str, Any], item: Optional[dict[str, Any]] = None) -> str:
        source = item or {}
        return str(
            event.get("item_id")
            or source.get("id")
            or source.get("call_id")
            or f"output_{event.get('output_index', 0)}"
        )

    def get_tool_state(
        event: dict[str, Any], item: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        nonlocal next_tool_index
        key = tool_key(event, item)
        state = tool_states.get(key)
        if state is None:
            index_value = event.get("output_index")
            index = int(index_value) if isinstance(index_value, int) else next_tool_index
            state = {
                "index": index,
                "started": False,
                "arguments_streamed": False,
                "id": "",
                "name": "",
            }
            next_tool_index = max(next_tool_index, index + 1)
            tool_states[key] = state
        if item:
            state["id"] = str(
                item.get("call_id")
                or item.get("id")
                or state["id"]
                or f"call_{uuid.uuid4().hex}"
            )
            state["name"] = str(item.get("name") or state["name"] or "")
        return state

    def tool_start_delta(state: dict[str, Any]) -> dict[str, Any]:
        state["started"] = True
        if not state["id"]:
            state["id"] = f"call_{uuid.uuid4().hex}"
        return {
            "tool_calls": [
                {
                    "index": state["index"],
                    "id": state["id"],
                    "type": "function",
                    "function": {"name": state["name"], "arguments": ""},
                }
            ]
        }

    async def handle_event(raw_event: str) -> AsyncIterator[bytes]:
        nonlocal saw_tool_call, terminal_reason
        event_name, event = _sse_event(raw_event)
        if event is None:
            return
        event_type = str(event.get("type") or event_name or "")

        if event_type == "response.incomplete":
            response_data = event.get("response") or {}
            details = response_data.get("incomplete_details") or {}
            terminal_reason = "length" if details.get("reason") == "max_output_tokens" else "incomplete"
            return
        if event_type in ("response.reasoning_text.delta", "response.reasoning_summary_text.delta"):
            # Don't expose or reconstruct hidden reasoning. Admin UI can show
            # explicit provider-returned text with a distinguishable label.
            delta = event.get("delta")
            if show_playground_reasoning and isinstance(delta, str) and delta:
                field = "reasoning_summary" if event_type == "response.reasoning_summary_text.delta" else "reasoning_content"
                yield _chat_chunk(model, chunk_id, created, {field: delta})
            return
        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                if on_text is not None:
                    on_text(delta)
                yield _chat_chunk(model, chunk_id, created, {"content": delta})
            return

        if event_type == "response.content_part.delta":
            part = event.get("delta")
            if show_playground_reasoning and isinstance(part, dict) and part.get("type") in ("reasoning_text", "summary_text", "reasoning_summary_text"):
                delta = _content_part_text(part)
                if delta:
                    yield _chat_chunk(model, chunk_id, created, {"reasoning_content" if part.get("type") == "reasoning_text" else "reasoning_summary": delta})
                return
            delta = _content_part_text(part)
            if delta:
                if on_text is not None:
                    on_text(delta)
                yield _chat_chunk(model, chunk_id, created, {"content": delta})
            return

        item = event.get("item") if isinstance(event.get("item"), dict) else None
        if (
            event_type == "response.output_item.added"
            and item
            and item.get("type") == "function_call"
        ):
            saw_tool_call = True
            state = get_tool_state(event, item)
            if not state["started"]:
                yield _chat_chunk(model, chunk_id, created, tool_start_delta(state))
            return

        if event_type == "response.function_call_arguments.delta":
            saw_tool_call = True
            state = get_tool_state(event)
            delta = event.get("delta")
            if not state["started"]:
                yield _chat_chunk(model, chunk_id, created, tool_start_delta(state))
            if isinstance(delta, str) and delta:
                state["arguments_streamed"] = True
                yield _chat_chunk(
                    model,
                    chunk_id,
                    created,
                    {
                        "tool_calls": [
                            {
                                "index": state["index"],
                                "function": {"arguments": delta},
                            }
                        ]
                    },
                )
            return

        if (
            event_type == "response.output_item.done"
            and item
            and item.get("type") == "function_call"
        ):
            saw_tool_call = True
            state = get_tool_state(event, item)
            if not state["started"]:
                yield _chat_chunk(model, chunk_id, created, tool_start_delta(state))
            arguments = item.get("arguments")
            if (
                isinstance(arguments, str)
                and arguments
                and not state["arguments_streamed"]
            ):
                yield _chat_chunk(
                    model,
                    chunk_id,
                    created,
                    {
                        "tool_calls": [
                            {
                                "index": state["index"],
                                "function": {"arguments": arguments},
                            }
                        ]
                    },
                )
            return

    try:
        while pending is not None:
            done, _ = await asyncio.wait({pending}, timeout=heartbeat_seconds)
            if not done:
                yield b": aiproxy keep-alive\n\n"
                continue
            try:
                chunk = pending.result()
            except StopAsyncIteration:
                pending = None
                break

            pending = asyncio.create_task(anext(upstream_iter))
            if not chunk:
                continue
            completion.feed(chunk)
            if on_upstream_bytes is not None:
                on_upstream_bytes(chunk)
            text_buffer += chunk.decode("utf-8", errors="replace")
            events, text_buffer = _pop_sse_events(text_buffer)
            for raw_event in events:
                async for converted in handle_event(raw_event):
                    yield converted

        if text_buffer.strip():
            async for converted in handle_event(text_buffer):
                yield converted

        completion.finish()
        finish_reason = terminal_reason or ("tool_calls" if saw_tool_call else "stop")
        yield _chat_chunk(model, chunk_id, created, {}, finish_reason=finish_reason)
        yield b"data: [DONE]\n\n"
    finally:
        if pending is not None and not pending.done():
            pending.cancel()


async def _passthrough_stream(
    response: httpx.Response,
    *,
    on_first: Callable[[], None],
    on_upstream_bytes: Callable[[bytes], None],
) -> AsyncIterator[bytes]:
    marked = False
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        if not marked:
            marked = True
            on_first()
        on_upstream_bytes(chunk)
        yield chunk


async def chat_completions(
    request: Request,
    background_tasks: BackgroundTasks,
    api_key_record: sqlite3.Row = Depends(_impl.validate_api_key),
) -> Response:
    payload = await request.json()

    if payload.get("stream") is not True or payload.get("background") is True:
        return await _original_chat_completions(request, background_tasks, api_key_record)
    return await _stream_chat_response(request, payload, api_key_record)


async def _stream_chat_response(request, payload, api_key_record, *, playground_target=None):
    """The same live stream for the API and the authenticated Playground.

    The optional target is internal only; an API request cannot choose it via
    JSON. Explicit Playground provider selection must never silently use a
    different provider sharing the same model ID.
    """
    requested_model = str(payload.get("model") or "")
    if not requested_model:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing model in request payload",
        )

    from compute_scheduler import order_candidates
    from compute_plane import ComputeInferenceError, ComputeQueueError, candidate_pool, _wait_timeout
    import routing_preferences as routing
    direct_target = playground_target is not None and playground_target[0] != "group"
    preference = None if direct_target else routing.for_request(_impl, requested_model)
    queue_budget = error_policy.queue_budget(preference, _wait_timeout(), requested_model)
    quota_retry = getattr(_impl, "codex_quota_retry_response", None)
    if playground_target and playground_target[0] == "provider":
        provider = _impl.find_provider(playground_target[1])
        if provider is None or requested_model not in _impl.get_models_for_provider(playground_target[1]):
            raise HTTPException(400, "Selected provider/model is no longer available")
        candidates = [_impl.provider_to_endpoint(provider, requested_model)]
    elif requested_model == "local/auto" and (not playground_target or playground_target[0] == "compute"):
        from compute_plane import automatic_endpoints
        try:
            candidates = automatic_endpoints(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not candidates:
            raise HTTPException(status_code=404, detail="No worker model supports the requested automatic tier")
    elif playground_target and playground_target[0] == "compute":
        from compute_plane import endpoints as compute_endpoints
        candidates = compute_endpoints(requested_model)
        if not candidates:
            raise HTTPException(404, "Compute model is not ready on a connected worker")
    else:
        resolution_started_at = datetime.utcnow().isoformat()
        try:
            candidates = (_impl.resolve_group(requested_model) if playground_target
                          else _impl.resolve_requested_model(requested_model))
        except HTTPException as exc:
            retry = quota_retry(requested_model, payload) if quota_retry and exc.status_code == 503 else None
            if retry is not None:
                return _impl.log_codex_quota_retry(retry, api_key_record, requested_model, resolution_started_at)
            raise
    endpoints = routing.apply(order_candidates(candidates, payload), preference)
    api_key_value = api_key_record["key"]
    api_key_name = api_key_record["name"] if "name" in api_key_record.keys() else None
    prompt_text = _impl.extract_prompt(payload)
    request_id = getattr(getattr(request, "state", None), "active_tracking_id", None) or uuid.uuid4().hex
    import adaptive_router
    adaptive_router.observe(requested_model, endpoints, payload, request_id, preference=preference)
    import reasoning_policy as reasoning
    reasoning.observe_dispatch(request, request_id)
    requested_effort = reasoning.requested(payload)
    override_effort = reasoning.get_override({} if direct_target else reasoning.read(_impl, requested_model), payload)
    sent_effort = None
    reasoning_skips = 0
    preflight_errors = []
    attempt_no = 0
    started_monotonic = time.monotonic()
    started_at = datetime.utcnow().isoformat()
    last_error: Optional[str] = None
    last_queue_error = None
    pooled_compute_indices = set()
    fallback_client_error = not direct_target and _impl.free_pool_can_fallback_bad_request(requested_model, payload, len(endpoints))
    first_client_error: Optional[tuple[int, bytes, str, str, str, str, str]] = None
    unavailable_skip: Optional[tuple[str, str, str]] = None
    reported_retry_deadlines = []

    def playground_metadata(response, delivery):
        if playground_target is not None:
            response.headers["X-Playground-Delivery"] = delivery
            response.headers["X-Playground-Provider"] = quote(provider_name, safe="")
            response.headers["X-Playground-Model"] = quote(provider_model, safe="")
            response.headers["X-Request-ID"] = request_id
            response.headers["Cache-Control"] = "no-store, no-transform"
            response.headers["X-Accel-Buffering"] = "no"
        return response

    def timing(first_at: Optional[str] = None) -> tuple[str, Optional[float], float]:
        ended_at = datetime.utcnow().isoformat()
        total_ms = (time.monotonic() - started_monotonic) * 1000
        first_ms: Optional[float] = None
        if first_at:
            try:
                first_ms = (
                    datetime.fromisoformat(first_at) - datetime.fromisoformat(started_at)
                ).total_seconds() * 1000
            except Exception:
                first_ms = None
        return ended_at, first_ms, total_ms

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
        _impl.insert_provider_attempt(
            request_id,
            number,
            requested_model,
            provider_name,
            provider_model,
            status_code,
            action,
            diagnostic or error,
            attempt_started_at,
            datetime.utcnow().isoformat(),
            (time.monotonic() - attempt_started_monotonic) * 1000,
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
        _impl.insert_log(api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model, status_code, started_at, None,
                        ended_at, first_ms, total_ms, prompt_text, None, diagnostic,
                        request_id=request_id)
        return _impl.JSONResponse({"detail": str(diagnostic), "error": {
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
        provider_payload = _impl.prepare_provider_chat_payload(
            reasoning.apply(payload, override_effort) if override_effort is not None else payload, endpoint, provider_model
        )
        cooldown_remaining = _impl.provider_cooldown_remaining(endpoint)
        unavailable_remaining = (_impl.provider_cooldown_remaining(
            endpoint, scope=_impl.FREE_POOL_UNAVAILABLE_SCOPE
        ) if fallback_client_error else 0.0)
        cooldown_remaining = max(cooldown_remaining, unavailable_remaining)
        if cooldown_remaining > 0:
            reported = _impl.provider_cooldown_remaining(endpoint, scope=_impl.PROVIDER_REPORTED_RETRY_SCOPE)
            if reported > 0 and not unavailable_remaining:
                _impl.collect_reported_retry(reported_retry_deadlines, endpoint, cooldown_remaining)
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
        preflight_reason = _impl.provider_preflight_skip_reason(
            provider_payload, endpoint
        )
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
        response: Optional[httpx.Response] = None
        compute_returned = False
        received_response = False
        dispatch_started = False
        try:
            if endpoint.get("api_mode") == "compute_worker":
                # Preserve the default-private trust boundary for true SSE requests.
                if not endpoint.get("allow_private") and payload.get("aiproxy_visibility") != "public":
                    record_attempt(number, provider_name, provider_model, None, "privacy_skip",
                                   "Compute node is not trusted for private requests",
                                   attempt_started_at, attempt_started_monotonic)
                    last_error = error_policy.Diagnostic("privacy_restricted")
                    continue
                from compute_plane import forward_http as compute_forward, sse_has_output
                pool = candidate_pool(endpoints, endpoint_index)
                pooled_compute_indices.update(range(endpoint_index + 1, endpoint_index + len(pool)))

                def selected(worker):
                    nonlocal endpoint, provider_name, provider_model, sent_effort
                    sent_effort = reasoning.requested(provider_payload)
                    endpoint = worker
                    provider_name = str(worker.get("name", "unknown"))
                    provider_model = str(worker.get("model") or "")

                compute_response = await compute_forward(
                    endpoint, dict(provider_payload), request_id=request_id,
                    candidates=pool, on_selected=selected,
                    disconnected=request.is_disconnected,
                    **queue_budget.options(),
                    **({"free_pool_scope": True} if fallback_client_error else {}),
                )
                compute_returned = True
                if isinstance(compute_response, StreamingResponse):
                    # StreamingResponse is merely *prepared* here. The worker
                    # may fail or the client may disconnect after headers.
                    original_iterator = compute_response.body_iterator

                    async def metered_compute_stream():
                        first_at: Optional[str] = None
                        completed = False
                        stream_error: Optional[str] = None
                        stream_outcome = "cancelled"
                        # Bounded SSE prefix for visible assistant text in
                        # standard Request Logs. Excludes reasoning deltas.
                        text_capture = bytearray()
                        try:
                            async for part in original_iterator:
                                if first_at is None and sse_has_output(part):
                                    first_at = datetime.utcnow().isoformat()
                                if isinstance(part, bytes) and len(text_capture) < 65536:
                                    text_capture.extend(part[:65536 - len(text_capture)])
                                yield part
                            if getattr(compute_response,"compute_stream_error",None):
                                stream_outcome="interrupted"
                                stream_error="Compute stream interrupted"
                            else:
                                completed = True
                                stream_outcome = "completed"
                        except asyncio.CancelledError:
                            stream_error = "Compute stream cancelled"
                            raise
                        except Exception:
                            stream_outcome = "interrupted"
                            stream_error = "Compute stream interrupted"
                            raise
                        finally:
                            from anyio import CancelScope
                            with CancelScope(shield=True):
                                close = getattr(original_iterator, "aclose", None)
                                if close is not None:
                                    await close()
                            # Headers were sent as HTTP 200. Keep the actual
                            # HTTP status separate from the stream outcome.
                            action = ("success" if completed else
                                      "stream_error" if stream_outcome == "interrupted"
                                      else "stream_cancelled")
                            if not completed and stream_error is None:
                                stream_error = "Compute stream stopped before completion"
                            ended_at, first_ms, total_ms = timing(first_at)
                            # No arbitrary worker stream content in log metadata.
                            record_attempt(number, provider_name, provider_model,
                                           200, action, stream_error,
                                           attempt_started_at, attempt_started_monotonic)
                            try:
                                output_text = _impl.extract_output_from_body(
                                    bytes(text_capture), "text/event-stream"
                                )
                            except (ValueError, TypeError):
                                output_text = ""
                            _impl.insert_log(
                                api_key_value, api_key_name, requested_model,
                                requested_model, provider_name, provider_model,
                                200, started_at, first_at, ended_at, first_ms,
                                total_ms, prompt_text, output_text or None,
                                stream_error, request_id=request_id,
                                stream_outcome=stream_outcome,
                            )

                    compute_response.body_iterator = metered_compute_stream()
                    return playground_metadata(compute_response, "stream")

                # Defensive fallback: compute forward normally returns
                # StreamingResponse for stream=true.
                record_attempt(number, provider_name, provider_model, 200,
                               "success", None, attempt_started_at,
                               attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing()
                _impl.insert_log(
                    api_key_value, api_key_name, requested_model,
                    requested_model, provider_name, provider_model, 200,
                    started_at, None, ended_at, first_ms, total_ms,
                    prompt_text, None, None, request_id=request_id,
                )
                return playground_metadata(compute_response, "buffered")
            await _impl.ensure_provider_token(endpoint)
            if _impl.http_client is None:
                raise RuntimeError("HTTP client is not initialized")

            api_mode = str(endpoint.get("api_mode", "openai_chat_completions"))
            responses_mode = api_mode in {"openai_responses", "codex_responses"}
            if responses_mode:
                upstream_payload = _impl.chat_to_responses_payload(
                    provider_payload, provider_model
                )
                target_url = _impl.resolve_responses_url(endpoint)
            else:
                upstream_payload = provider_payload
                target_url = _impl.resolve_endpoint_url(endpoint)

            request_obj = _impl.http_client.build_request(
                "POST",
                target_url,
                json=upstream_payload,
                headers=_impl.build_provider_headers(endpoint),
            )
            quota_ticket = quota.observe_start(endpoint, upstream_payload)
            sent_effort = reasoning.requested(upstream_payload)
            dispatch_started = True
            response = await _impl.http_client.send(request_obj, stream=True)
            received_response = True
            quota.observe_response(quota_ticket, response)
            upstream_status = response.status_code
            shadow_retry_hint = shadow.response_hint(response)
            content_type = response.headers.get("content-type", "application/json")
            buffered_error_content: Optional[bytes] = None

            if upstream_status != 200:
                buffered_error_content = await response.aread()
                quota.observe_body(quota_ticket, buffered_error_content)
                initial_error_text = buffered_error_content.decode("utf-8", errors="replace")
                if (
                    not responses_mode
                    and _impl.is_unsupported_reasoning_content_error(
                        upstream_status, initial_error_text
                    )
                ):
                    sanitized_payload = _impl.payload_without_reasoning_content(
                        provider_payload
                    )
                    if sanitized_payload != provider_payload:
                        record_attempt(
                            number,
                            provider_name,
                            provider_model,
                            upstream_status,
                            "retry_sanitized",
                            initial_error_text,
                            attempt_started_at,
                            attempt_started_monotonic,
                        )
                        await response.aclose()
                        provider_payload = sanitized_payload
                        upstream_payload = provider_payload
                        number, attempt_started_at, attempt_started_monotonic = begin_attempt()
                        shadow_ticket = shadow.observe_start(endpoint)
                        shadow_retry_hint = None
                        request_obj = _impl.http_client.build_request(
                            "POST",
                            target_url,
                            json=upstream_payload,
                            headers=_impl.build_provider_headers(endpoint),
                        )
                        quota_ticket = quota.observe_start(endpoint, upstream_payload)
                        received_response = False
                        response = await _impl.http_client.send(
                            request_obj, stream=True
                        )
                        received_response = True
                        quota.observe_response(quota_ticket, response)
                        upstream_status = response.status_code
                        shadow_retry_hint = shadow.response_hint(response)
                        content_type = response.headers.get(
                            "content-type", "application/json"
                        )
                        buffered_error_content = None

            if upstream_status in _FALLBACK_STATUSES:
                _impl.apply_provider_cooldown_from_response(
                    endpoint, response, retry_deadlines=reported_retry_deadlines
                )

            if upstream_status != 200:
                content = (
                    buffered_error_content
                    if buffered_error_content is not None
                    else await response.aread()
                )
                if buffered_error_content is None:
                    quota.observe_body(quota_ticket, content)
                await response.aclose()
                response = None
                raw_text = content.decode("utf-8", errors="replace")
                first_response_at = datetime.utcnow().isoformat()

                if (
                    api_mode == "codex_responses"
                    and _impl.response_indicates_token_expired(upstream_status, raw_text)
                ):
                    error_msg = _impl.codex_reauth_message(provider_name)
                    _impl.mark_provider_reauth_required(provider_name, error_msg)
                    record_attempt(number, provider_name, provider_model, upstream_status, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    _impl.insert_log(
                        api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model, upstream_status, started_at,
                        first_response_at, ended_at, first_ms, total_ms, prompt_text,
                        None, error_msg, request_id=request_id,
                    )
                    last_error = error_msg
                    continue

                if _impl.looks_like_html_response(raw_text, content_type):
                    error_msg = _impl.provider_html_error(api_mode, raw_text)
                    if not _impl.looks_like_cloudflare_challenge(raw_text):
                        return terminal_failure(error_policy.Diagnostic("invalid_provider_response"), action="invalid_response")
                    record_attempt(number, provider_name, provider_model, 502, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    _impl.insert_log(
                        api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model, 502, started_at,
                        first_response_at, ended_at, first_ms, total_ms, prompt_text,
                        None, error_msg, request_id=request_id,
                    )
                    last_error = f"{provider_name} returned HTML challenge: {error_msg}"
                    continue

                if error_policy.ambiguous_status(upstream_status, raw_text):
                    return terminal_failure(error_policy.Diagnostic("execution_uncertain", upstream_status=upstream_status))
                error_msg = raw_text
                retry_model = _impl.codex_note_error(endpoint, upstream_status, error_msg) if hasattr(_impl, "codex_note_error") else False
                if fallback_client_error and upstream_status in _impl.FREE_POOL_CLIENT_ERROR_STATUSES:
                    _impl.free_pool_unavailable_cooldown(endpoint, upstream_status, error_msg)
                    if first_client_error is None or (first_client_error[0] in {404, 410} and upstream_status in {400, 422}):
                        first_client_error = (upstream_status, content, content_type, provider_name, provider_model, error_msg, first_response_at)
                    record_attempt(number, provider_name, provider_model, upstream_status, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    continue
                if retry_model or upstream_status in _FALLBACK_STATUSES:
                    record_attempt(number, provider_name, provider_model, upstream_status, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                    last_error = error_policy.status_diagnostic(upstream_status, error_msg) or error_policy.Diagnostic("provider_unavailable")
                    continue

                record_attempt(number, provider_name, provider_model, upstream_status, "returned_error", error_msg, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing(first_response_at)
                _impl.insert_log(
                    api_key_value, api_key_name, requested_model, requested_model,
                    provider_name, provider_model, upstream_status, started_at,
                    first_response_at, ended_at, first_ms, total_ms, prompt_text,
                    None, error_msg, request_id=request_id,
                )
                return Response(content, status_code=upstream_status, media_type=content_type)

            if "text/html" in content_type.lower():
                content = await response.aread()
                quota.observe_body(quota_ticket, content)
                await response.aclose()
                response = None
                raw_text = content.decode("utf-8", errors="replace")
                first_response_at = datetime.utcnow().isoformat()
                error_msg = _impl.provider_html_error(api_mode, raw_text)
                if not _impl.looks_like_cloudflare_challenge(raw_text):
                    return terminal_failure(error_policy.Diagnostic("invalid_provider_response"), action="invalid_response")
                _impl.set_provider_cooldown(
                    endpoint, _impl.PROVIDER_TRANSIENT_COOLDOWN_SECONDS
                )
                record_attempt(number, provider_name, provider_model, 502, "fallback", error_msg, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing(first_response_at)
                _impl.insert_log(
                    api_key_value, api_key_name, requested_model, requested_model,
                    provider_name, provider_model, 502, started_at,
                    first_response_at, ended_at, first_ms, total_ms, prompt_text,
                    None, error_msg, request_id=request_id,
                )
                last_error = f"{provider_name} returned HTML challenge: {error_msg}"
                continue

            # Some OpenAI-compatible servers return valid buffered JSON even
            # when stream was requested. Keep the existing compatibility path,
            # but validate it instead of treating arbitrary bytes as success.
            if "application/json" in content_type.lower():
                content = await response.aread()
                quota.observe_body(quota_ticket, content)
                await response.aclose()
                if responses_mode:
                    result = error_policy.responses_json(content)
                    output_text = (_impl.playground_visible_answer(content.decode("utf-8", errors="replace"))
                                   if playground_target is not None else _impl.extract_response_text(result))
                else:
                    error_policy.chat_json(content)
                    output_text = _impl.extract_output_from_body(content, content_type)
                _impl.clear_provider_cooldown(endpoint)
                if hasattr(_impl, "codex_note_success"):
                    _impl.codex_note_success(endpoint)
                record_attempt(number, provider_name, provider_model, 200, "success", None,
                               attempt_started_at, attempt_started_monotonic)
                first_at = datetime.utcnow().isoformat()
                ended_at, first_ms, total_ms = timing(first_at)
                _impl.insert_log(api_key_value, api_key_name, requested_model, requested_model,
                    provider_name, provider_model, 200, started_at, first_at, ended_at,
                    first_ms, total_ms, prompt_text, output_text, None, request_id=request_id)
                if responses_mode and playground_target is not None:
                    # Preserve explicit buffered provider reasoning and real finish
                    # status; do not pretend a buffered payload arrived in chunks.
                    message = {"role": "assistant", "content": output_text}
                    for item in result.get("output") or []:
                        if not isinstance(item, dict) or item.get("type") != "reasoning":
                            continue
                        for field, part_type, dest in (("summary", "summary_text", "reasoning_summary"),
                                                       ("content", "reasoning_text", "reasoning_content")):
                            for part in item.get(field) or []:
                                if isinstance(part, dict) and part.get("type") == part_type and isinstance(part.get("text"), str):
                                    message[dest] = message.get(dest, "") + part["text"]
                    finish = ("length" if (result.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
                              else "incomplete" if result.get("status") == "incomplete" else "stop")
                    return playground_metadata(_impl.JSONResponse({"choices": [{"index": 0, "message": message,
                                                        "finish_reason": finish}]}), "buffered")
                if responses_mode:
                    return playground_metadata(StreamingResponse(_impl.sse_chat_chunks(provider_model, output_text),
                                             media_type="text/event-stream"), "buffered")
                return playground_metadata(Response(content, media_type=content_type), "buffered")

            reasoning.observe_dispatch(request, request_id, sent_effort, status=upstream_status)
            first_response_at: Optional[str] = None
            captured = bytearray()
            text_parts: list[str] = []
            stream_error: Optional[str] = None
            stream_outcome = "cancelled"

            def mark_first() -> None:
                nonlocal first_response_at
                if first_response_at is None:
                    first_response_at = datetime.utcnow().isoformat()

            completion = error_policy.SSECompletion("responses" if responses_mode else "chat")

            def capture(chunk: bytes) -> None:
                completion.feed(chunk)
                quota.observe_bytes(quota_ticket, chunk)
                if len(captured) < 12000:
                    captured.extend(chunk[: 12000 - len(captured)])

            def capture_text(text: str) -> None:
                text_parts.append(text)

            async def body() -> AsyncIterator[bytes]:
                nonlocal stream_error, stream_outcome
                try:
                    if responses_mode:
                        async for out in responses_to_chat_sse(
                            response,
                            provider_model,
                            on_first=mark_first,
                            on_upstream_bytes=capture,
                            on_text=capture_text,
                            show_playground_reasoning=playground_target is not None,
                        ):
                            yield out
                    else:
                        async for out in _passthrough_stream(
                            response,
                            on_first=mark_first,
                            on_upstream_bytes=capture,
                        ):
                            yield out
                    completion.finish()
                    stream_outcome = "completed"
                except asyncio.CancelledError:
                    stream_error = "Stream cancelled by client"
                    raise
                except Exception:
                    stream_outcome = "interrupted"
                    stream_error = "Upstream stream interrupted"
                    raise
                finally:
                    from anyio import CancelScope
                    with CancelScope(shield=True):
                        await response.aclose()
                    if stream_outcome == "completed":
                        _impl.clear_provider_cooldown(endpoint)
                        if hasattr(_impl, "codex_note_success"):
                            _impl.codex_note_success(endpoint)
                    elif stream_outcome == "interrupted":
                        _impl.set_provider_cooldown(
                            endpoint, _impl.PROVIDER_TIMEOUT_COOLDOWN_SECONDS
                        )
                    if stream_outcome != "completed" and stream_error is None:
                        stream_error = "Stream stopped before completion"
                    record_attempt(
                        number,
                        provider_name,
                        provider_model,
                        200,
                        ("success" if stream_outcome == "completed" else
                         "stream_error" if stream_outcome == "interrupted"
                         else "stream_cancelled"),
                        stream_error,
                        attempt_started_at,
                        attempt_started_monotonic,
                    )
                    ended_at, first_ms, total_ms = timing(first_response_at)
                    if text_parts:
                        output_text = "".join(text_parts)
                    elif captured:
                        if responses_mode and playground_target is not None:
                            # Never fall back to raw provider reasoning when
                            # the Playground receives no final answer.
                            output_text = ""
                        elif responses_mode:
                            output_text = _impl.extract_response_text_from_sse(
                                bytes(captured)
                            )
                        else:
                            output_text = _impl.extract_output_from_body(
                                bytes(captured), content_type
                            )
                    else:
                        output_text = ""
                    _impl.insert_log(
                        api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model,
                        200, started_at,
                        first_response_at, ended_at, first_ms, total_ms, prompt_text,
                        output_text, stream_error, request_id=request_id,
                        stream_outcome=stream_outcome,
                    )

            media_type = "text/event-stream" if responses_mode else content_type
            return playground_metadata(StreamingResponse(
                body(),
                status_code=200,
                media_type=media_type,
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "X-Accel-Buffering": "no",
                },
            ), "stream")

        except asyncio.CancelledError:
            from anyio import CancelScope
            with CancelScope(shield=True):
                if response is not None:
                    await response.aclose()
                diagnostic = error_policy.Diagnostic("client_cancelled")
                record_attempt(number, provider_name, provider_model, 499, "stream_cancelled",
                               diagnostic, attempt_started_at, attempt_started_monotonic)
                ended_at, first_ms, total_ms = timing()
                _impl.insert_log(api_key_value, api_key_name, requested_model, requested_model,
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
            error_msg = error_policy.Diagnostic("execution_uncertain" if exc.outcome == "uncertain" else "invalid_provider_response")
            record_attempt(number, provider_name, provider_model, exc.status_code,
                           "compute_no_retry", error_msg, attempt_started_at, attempt_started_monotonic)
            ended_at, first_ms, total_ms = timing()
            _impl.insert_log(api_key_value, api_key_name, requested_model, requested_model,
                             provider_name, provider_model, exc.status_code, started_at, None,
                             ended_at, first_ms, total_ms, prompt_text, None, error_msg,
                             request_id=request_id)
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
            _impl.set_provider_cooldown(endpoint, _impl.PROVIDER_TIMEOUT_COOLDOWN_SECONDS)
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
        _impl.insert_log(api_key_value, api_key_name, requested_model, requested_model,
                        provider_name, provider_model, final_status, started_at, None,
                        ended_at, first_ms, total_ms, prompt_text, None, rejection, request_id=request_id)
        return _impl.JSONResponse({"detail": str(rejection), "error": {
            "message": str(rejection), **rejection.metadata()}}, status_code=final_status,
            headers={"X-Request-ID": request_id})

    if first_client_error is not None:
        client_status, content, content_type, provider_name, provider_model, error_msg, first_response_at = first_client_error
        ended_at, first_ms, total_ms = timing(first_response_at)
        public_status = 503 if client_status in {404, 410} else client_status
        _impl.insert_log(
            api_key_value, api_key_name, requested_model, requested_model,
            provider_name, provider_model, public_status, started_at,
            first_response_at, ended_at, first_ms, total_ms, prompt_text,
            None, error_msg, request_id=request_id,
        )
        if public_status == 503:
            return _impl.free_pool_unavailable_response()
        return Response(content, status_code=client_status, media_type=content_type)

    if unavailable_skip is not None:
        provider_name, provider_model, unavailable_reason = unavailable_skip
        ended_at, first_ms, total_ms = timing(None)
        _impl.insert_log(
            api_key_value, api_key_name, requested_model, requested_model,
            provider_name, provider_model, 503, started_at, None, ended_at,
            first_ms, total_ms, prompt_text, None, unavailable_reason, request_id=request_id,
        )
        return _impl.free_pool_unavailable_response()

    ended_at, first_ms, total_ms = timing(None)
    last_endpoint = endpoints[-1] if endpoints else {}
    queue_failed = last_queue_error is not None and last_error == error_policy.queue(last_queue_error.reason)
    unsupported = reasoning_skips > 0 and reasoning_skips == attempt_no
    retry = quota_retry(requested_model, payload) if quota_retry and not queue_failed else None
    if retry is not None:
        return _impl.log_codex_quota_retry(
            retry, api_key_record, requested_model, started_at, request_id=request_id,
            provider=str(last_endpoint.get("name", "unknown")),
            provider_model=str(last_endpoint.get("model", "unknown")), total_ms=total_ms,
        )
    reported_retry = _impl.reported_provider_retry(reported_retry_deadlines)
    if reported_retry is not None and not queue_failed:
        delay, endpoint = reported_retry
        message = "Provider rate limit reached. Retry after the indicated delay."
        _impl.insert_log(api_key_value, api_key_name, requested_model, requested_model,
                         str(endpoint.get("name", "unknown")), str(endpoint.get("model", "unknown")),
                         429, started_at, None, ended_at, first_ms, total_ms, prompt_text, None,
                         message, request_id=request_id, retry_after_seconds=delay)
        return _impl.JSONResponse({"error": {"message": message, "code": "rate_limit_exceeded"}},
                                  status_code=429, headers={"Retry-After": str(delay)})
    if unsupported:
        last_error = error_policy.Diagnostic("unsupported_feature")
    final_status = 422 if unsupported else last_queue_error.status_code if queue_failed else 502
    _impl.insert_log(
        api_key_value, api_key_name, requested_model, requested_model,
        str(last_endpoint.get("name", "unknown")),
        str(last_endpoint.get("model", "unknown")), final_status, started_at, None,
        ended_at, first_ms, total_ms, prompt_text, None, last_error,
        request_id=request_id,
    )
    if queue_failed:
        last_queue_error.headers={**(last_queue_error.headers or {}),"X-Request-ID":request_id,
                                  "X-Compute-Error":last_queue_error.reason}
        raise last_queue_error
    if isinstance(last_error, error_policy.Diagnostic):
        return _impl.JSONResponse({"detail": str(last_error), "error": {
            "message": str(last_error), **last_error.metadata()}},
            status_code=final_status, headers={"X-Request-ID": request_id})
    raise HTTPException(
        status_code=final_status,
        detail=last_error or "All provider endpoints failed",
    )


@app.post("/admin/playground/stream", dependencies=[Depends(_impl.verify_admin)])
async def admin_playground_stream(
    request: Request,
    provider: str = Form(...),
    model: str = Form(...),
    prompt: str = Form(...),
    image: Optional[UploadFile] = File(None),
    aiproxy_visibility: str = Form("private"),
    reasoning_effort: str = Form(""),
    history: str = Form(""),
    output_tokens: str = Form(""),
) -> Response:
    """Serve the real stream directly; no ASGITransport buffering or secondary API key."""
    origin = request.headers.get("origin", "")
    if (not origin or urlparse(origin).netloc != request.url.netloc
            or request.headers.get("X-SimpleAI-Admin-Action") != "1"):
        raise HTTPException(403, "Same-origin explicit admin action required")
    if aiproxy_visibility not in ("private", "public"):
        raise HTTPException(400, "Invalid compute prompt visibility")
    if not prompt.strip():
        raise HTTPException(400, "Enter a message")
    conversation = _impl.parse_playground_history(history)
    image_data_url, _ = await _impl.image_upload_to_data_url(image)
    target = _impl.parse_playground_target(provider)
    target_type, target_name = target
    # Retain exactly the existing Playground's validation, including local
    # image rejection and explicit group/provider/model binding.
    _impl.build_playground_curl_for_target(provider, model, prompt,
        image_data_url=image_data_url, visibility=aiproxy_visibility,
        reasoning_effort=reasoning_effort, history=conversation, output_tokens=output_tokens, stream=True)
    if target_type == "provider" and target_name not in {p["name"] for p in _impl.playground_chat_targets()}:
        raise HTTPException(400, "Selected provider is not available for chat")
    payload = {"model": model, "messages": _impl.build_playground_messages(prompt, image_data_url, conversation),
               "stream": True, **_impl.playground_reasoning_fields(reasoning_effort, compute=target_type == "compute")}
    if target_type == "compute":
        payload["max_tokens"] = _impl.playground_output_tokens(model, output_tokens)
        if aiproxy_visibility == "public":
            payload["aiproxy_visibility"] = "public"
    # Group requests and explicit provider requests keep private-by-default
    # semantics. Admin authentication is already checked; log the admin caller
    # without issuing or persisting any new credentials.
    activate = getattr(request.state, "activate_admin_playground_tracking", None)
    if activate is not None:
        activate(payload, target)
    response = await _stream_chat_response(request, payload, {"key": None, "name": "Admin Playground"},
                                          playground_target=target)
    response.headers["Cache-Control"] = "no-store, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    return response


def _install_route() -> None:
    # FastAPI stores the endpoint object in APIRoute, so replacing the module
    # symbol alone does not affect an already-registered route.
    app.router.routes[:] = [
        route
        for route in app.router.routes
        if not (
            getattr(route, "path", None) == "/v1/chat/completions"
            and "POST" in (getattr(route, "methods", None) or set())
        )
    ]
    app.add_api_route(
        "/v1/chat/completions",
        chat_completions,
        methods=["POST"],
        response_class=Response,
    )


_install_route()
