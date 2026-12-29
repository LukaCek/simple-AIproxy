"""Runtime extension that adds live updates to the admin request-log page.

Completed request logs remain in the existing Logs table. Requests that are still
being processed are tracked in a small SQLite ActiveRequests table and merged
into the live admin feed. This keeps the feature working across Uvicorn workers
without creating duplicate completed Logs rows.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import json
import uuid
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.datastructures import MutableHeaders

import codex_entrypoint as _codex
import main as _impl

app = _codex.app
logger = logging.getLogger(__name__)

# This is a tracking lease, not an upstream timeout. An active request renews
# it even while queued or waiting for the first upstream byte.
HEARTBEAT_SECONDS = 30
LEASE_SECONDS = 600
RECOVERY_BATCH = 250
# Same visible output limit as Logs; only a transient per-request prefix.
PREVIEW_CHARS = 12000
PREVIEW_INTERVAL_SECONDS = 1.0
MAX_SSE_EVENT_BYTES = 2 * 1024 * 1024
# An old deployment had no lease or correlation ID. Give legacy markers a
# generous grace period before declaring their tracking outcome unknown.
LEGACY_GRACE_SECONDS = 86400


def init_active_requests_schema() -> None:
    """Create the shared table used for requests that have not finished yet."""
    _impl.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _impl.get_db_connection() as conn:
        # Serialize the additive schema migration across Uvicorn workers.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ActiveRequests (
                request_id TEXT PRIMARY KEY,
                api_key_name TEXT,
                api_key_hash TEXT,
                requested_model TEXT,
                provider_name TEXT,
                provider_model TEXT,
                started_at TEXT NOT NULL,
                prompt TEXT,
                created_at TEXT NOT NULL,
                lease_expires_at REAL,
                recovered_at TEXT,
                recovery_reason TEXT,
                partial_output TEXT,
                partial_truncated INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(ActiveRequests)")}
        for name, kind in (
            ("lease_expires_at", "REAL"),
            ("recovered_at", "TEXT"),
            ("recovery_reason", "TEXT"),
            ("partial_output", "TEXT"),
            ("partial_truncated", "INTEGER NOT NULL DEFAULT 0"),
            ("stream_requested", "INTEGER"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE ActiveRequests ADD COLUMN {name} {kind}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_requests_recovery "
            "ON ActiveRequests(recovered_at, lease_expires_at)"
        )
        conn.commit()


def _active_provider(payload: dict[str, Any]) -> tuple[str, str]:
    requested_model = str(payload.get("model") or "")
    if not requested_model:
        return "-", "-"
    try:
        endpoints = _impl.resolve_requested_model(requested_model)
    except Exception:
        return "-", requested_model
    if not endpoints:
        return "-", requested_model
    endpoint = endpoints[0]
    return (
        str(endpoint.get("name") or "-"),
        str(endpoint.get("model") or requested_model or "-"),
    )


def start_active_request(
    payload: dict[str, Any],
    authorization: str = "",
    request_id: Optional[str] = None,
    admin_target: Optional[tuple[str, str]] = None,
) -> str:
    """Persist a request before it is sent to an upstream provider."""
    init_active_requests_schema()
    active_id = request_id or uuid.uuid4().hex
    started_at = datetime.utcnow().isoformat()
    requested_model = str(payload.get("model") or "")
    if admin_target is None:
        provider_name, provider_model = _active_provider(payload)
    else:
        kind, name = admin_target
        provider_name = name if kind == "provider" else (
            "Local Compute" if kind == "compute" else f"group:{name}"
        )
        provider_model = requested_model
    prompt = _impl.extract_prompt(payload)

    api_key_name = "Admin Playground" if admin_target is not None else ""
    api_key_hash = ""
    if admin_target is None and authorization.startswith("Bearer "):
        token = authorization.split("Bearer ", 1)[1].strip()
        if token:
            api_key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
            try:
                record = _impl.get_api_key_record(token)
            except Exception:
                record = None
            if record is not None and "name" in record.keys():
                api_key_name = str(record["name"] or "")

    with _impl.get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO ActiveRequests (
                request_id, api_key_name, api_key_hash, requested_model,
                provider_name, provider_model, started_at, prompt, created_at,
                lease_expires_at, stream_requested
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                active_id,
                api_key_name,
                api_key_hash,
                requested_model,
                provider_name,
                provider_model,
                started_at,
                _impl.truncate_text(prompt),
                started_at,
                time.time() + LEASE_SECONDS, int(payload.get("stream") is True),
            ),
        )
        conn.commit()
    return active_id


def renew_active_request(request_id: str) -> bool:
    """Refresh only this still-live marker; never revive a recovered marker."""
    with _impl.get_db_connection() as conn:
        result = conn.execute(
            "UPDATE ActiveRequests SET lease_expires_at = ? "
            "WHERE request_id = ? AND recovered_at IS NULL",
            (time.time() + LEASE_SECONDS, request_id),
        )
        return result.rowcount == 1


async def _heartbeat(request_id: str) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            if not renew_active_request(request_id):
                return
        except Exception:
            # Transient SQLite contention must not affect the request path.
            logger.warning("Could not renew active-request tracking lease")


class AssistantTextPreview:
    """Bounded Chat Completions SSE parser, not a reconstruction of reasoning.

    Only actual choice.delta.content strings count. Role, tool arguments,
    reasoning fields, raw error payloads and malformed events are ignored.
    Parse completed events, so fragmented UTF-8/JSON and CRLF remain exact.
    """
    def __init__(self) -> None:
        self.buffer = b""
        self.data_lines: list[bytes] = []
        self.event_bytes = 0
        self.text = ""
        self.truncated = False
        self.disabled = False
        self.dirty = False

    def feed(self, chunk: bytes) -> None:
        if self.disabled or self.truncated or not chunk:
            return
        # Reject enormous protocol events without disrupting the actual request.
        if len(self.buffer) + len(chunk) > MAX_SSE_EVENT_BYTES:
            self.disabled = True
            return
        lines = (self.buffer + chunk).split(b"\n")
        self.buffer = lines.pop()
        for line in lines:
            line = line.rstrip(b"\r")
            if not line:
                if self.data_lines:
                    self._event(b"\n".join(self.data_lines))
                    self.data_lines.clear()
                    self.event_bytes = 0
                    if self.truncated:
                        self.buffer = b""
                        return
            elif line.startswith(b"data:"):
                value = line[5:].lstrip(b" ")
                self.event_bytes += len(value) + 1
                if self.event_bytes > MAX_SSE_EVENT_BYTES:
                    self.disabled = True
                    self.buffer = b""
                    self.data_lines.clear()
                    return
                self.data_lines.append(value)

    def _event(self, raw: bytes) -> None:
        if raw == b"[DONE]":
            return
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return
        if not isinstance(event, dict) or event.get("error"):
            return
        choices = event.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            text = delta.get("content") if isinstance(delta, dict) else None
            if not isinstance(text, str) or not text:
                continue
            remaining = PREVIEW_CHARS - len(self.text)
            self.text += text[:remaining]
            self.dirty = True
            if len(text) > remaining:
                self.truncated = True
                return


def write_active_preview(request_id: str, preview: AssistantTextPreview) -> bool:
    """Shared short-lived snapshot; no writes for unchanged output/each token."""
    with _impl.get_db_connection() as conn:
        # A preview must not hold up the actual response or regular DB writes.
        conn.execute("PRAGMA busy_timeout=100")
        result = conn.execute(
            "UPDATE ActiveRequests SET partial_output = ?, partial_truncated = ? "
            "WHERE request_id = ? AND recovered_at IS NULL",
            (preview.text[:PREVIEW_CHARS], int(preview.truncated), request_id),
        )
        return result.rowcount == 1


async def flush_active_preview(request_id: str, preview: AssistantTextPreview) -> None:
    while True:
        await asyncio.sleep(PREVIEW_INTERVAL_SECONDS)
        if not preview.dirty:
            continue
        try:
            # Offload SQLite to a bounded-rate worker thread, using an immutable
            # copy while stream chunks continue arriving. Cleanup can race a
            # pending write safely: it never inserts or revives a removed row.
            snapshot = AssistantTextPreview()
            snapshot.text, snapshot.truncated = preview.text, preview.truncated
            if not await asyncio.to_thread(write_active_preview, request_id, snapshot):
                return
            if (preview.text, preview.truncated) == (snapshot.text, snapshot.truncated):
                preview.dirty = False
        except Exception:
            # Preview is best-effort; do not log generated text or break streaming.
            logger.warning("Could not update active-request output preview")


def finish_active_request(request_id: Optional[str], interrupted: Optional[str] = None) -> None:
    """Remove a normal marker, or retain an unconfirmed terminal marker."""
    if not request_id:
        return
    with _impl.get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if interrupted is None or conn.execute(
            "SELECT 1 FROM Logs WHERE request_id = ? LIMIT 1", (request_id,)
        ).fetchone():
            conn.execute("DELETE FROM ActiveRequests WHERE request_id = ?", (request_id,))
        else:
            conn.execute(
                "UPDATE ActiveRequests SET recovered_at = ?, recovery_reason = ?, partial_output = NULL, partial_truncated = 0 "
                "WHERE request_id = ? AND recovered_at IS NULL",
                (datetime.utcnow().isoformat(), interrupted, request_id),
            )


def _legacy_cutoff(now: datetime) -> str:
    # Also respect installations with an unusually long upstream timeout.
    grace = max(LEGACY_GRACE_SECONDS, _impl.UPSTREAM_REQUEST_TIMEOUT_SECONDS * 2)
    return (now - timedelta(seconds=grace)).isoformat()


def recover_active_requests() -> int:
    """Reconcile a bounded batch of orphaned markers, not provider history.

    An expired lease means the tracking owner stopped reporting, not proof of
    an upstream failure. Legacy rows have no reliable owner; after the grace
    period preserve them separately with an explicitly unknown outcome.
    """
    init_active_requests_schema()
    now = datetime.utcnow()
    epoch = time.time()
    cutoff = _legacy_cutoff(now)
    with _impl.get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # A real terminal Logs row is authoritative, even if its owner died
        # before cleaning up the marker. Never synthesize a duplicate log.
        rows = conn.execute(
            """
            SELECT request_id, lease_expires_at FROM ActiveRequests
            WHERE recovered_at IS NULL AND (
                (lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                OR (lease_expires_at IS NULL AND started_at <= ?)
            )
            ORDER BY started_at LIMIT ?
            """,
            (epoch, cutoff, RECOVERY_BATCH),
        ).fetchall()
        for row in rows:
            request_id = row["request_id"]
            if conn.execute(
                "SELECT 1 FROM Logs WHERE request_id = ? LIMIT 1", (request_id,)
            ).fetchone():
                conn.execute("DELETE FROM ActiveRequests WHERE request_id = ?", (request_id,))
            else:
                reason = (
                    "Legacy running marker had no live owner; actual request outcome is unknown."
                    if row["lease_expires_at"] is None
                    else "Tracking lease expired (owner stopped reporting); actual request outcome is unknown."
                )
                conn.execute(
                    "UPDATE ActiveRequests SET recovered_at = ?, recovery_reason = ?, partial_output = NULL, partial_truncated = 0 "
                    "WHERE request_id = ? AND recovered_at IS NULL",
                    (now.isoformat(), reason, request_id),
                )
        return len(rows)


async def _recovery_loop() -> None:
    while True:
        try:
            recover_active_requests()
        except Exception:
            logger.warning("Could not reconcile active-request tracking")
        await asyncio.sleep(HEARTBEAT_SECONDS)


@app.on_event("startup")
async def start_tracking_recovery() -> None:
    # Run a bounded reconciliation even when no admin is viewing the logs.
    try:
        recover_active_requests()
    except Exception:
        logger.warning("Could not initialize active-request recovery")
    app.state.active_request_recovery_task = asyncio.create_task(_recovery_loop())


@app.on_event("shutdown")
async def stop_tracking_recovery() -> None:
    task = getattr(app.state, "active_request_recovery_task", None)
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        app.state.active_request_recovery_task = None


def list_active_requests(preview_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Return a fresh snapshot of live, not orphaned, request markers."""
    recover_active_requests()
    with _impl.get_db_connection() as conn:
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT request_id, api_key_name, api_key_hash, requested_model,
                       provider_name, provider_model, started_at, prompt, created_at, stream_requested,
                       CASE WHEN request_id = ? THEN partial_output ELSE NULL END AS preview_text,
                       CASE WHEN request_id = ? THEN partial_truncated ELSE 0 END AS preview_truncated
                FROM ActiveRequests
                WHERE recovered_at IS NULL AND (
                    lease_expires_at > ?
                    OR (lease_expires_at IS NULL AND started_at > ?)
                )
                ORDER BY started_at DESC
                """,
                (preview_id, preview_id, time.time(), _legacy_cutoff(datetime.utcnow())),
            ).fetchall()
        ]

    now = datetime.utcnow()
    for row in rows:
        try:
            started = datetime.fromisoformat(str(row.get("started_at") or ""))
            elapsed = max((now - started).total_seconds(), 0.0)
            duration = f"{elapsed:.2f}s"
        except Exception:
            duration = "-"

        row.update(
            {
                "id": row["request_id"],
                "group_name": row.get("requested_model"),
                "status_code": None,
                "status": "running",
                "running": True,
                "first_response_at": None,
                "ended_at": None,
                "first_response_ms": None,
                "total_ms": None,
                "duration": duration,
                "first_response": "-",
                "api_key_display": row.get("api_key_name") or "-",
                "output": row.pop("preview_text", None) or "",
                "output_partial": True,
                "output_truncated": bool(row.pop("preview_truncated", 0)),
                "error": None,
                "type": "LLM",
            }
        )
        row["modal_payload"] = {
            key: value
            for key, value in row.items()
            if key != "modal_payload"
        }
    return rows


def list_recovered_requests() -> list[dict[str, Any]]:
    """Return recent terminal tracking records without altering Logs analytics."""
    with _impl.get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(
            """
            SELECT request_id, api_key_name, api_key_hash, requested_model,
                   provider_name, provider_model, started_at, prompt, created_at,
                   recovered_at, recovery_reason, stream_requested
            FROM ActiveRequests
            WHERE recovered_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM Logs WHERE Logs.request_id=ActiveRequests.request_id)
            ORDER BY recovered_at DESC, started_at DESC LIMIT 200
            """
        ).fetchall()]
    for row in rows:
        row.update(
            id=row["request_id"], group_name=row["requested_model"],
            status="tracking_interrupted", running=False, status_code=None,
            first_response_at=None, ended_at=None, first_response_ms=None,
            total_ms=None, duration="-", first_response="-", output="",
            type="LLM", error=row["recovery_reason"],
            api_key_display=row.get("api_key_name") or "-",
        )
        row["modal_payload"] = dict(row)
    return rows


def list_logs_after_id(after_id: int = 0, limit: int = 100, preview_id: Optional[str] = None) -> dict[str, Any]:
    """Return newly completed logs and a snapshot of running requests."""
    safe_after_id = max(int(after_id), 0)
    safe_limit = min(max(int(limit), 1), 200)

    # list_logs returns newest-first. Reverse the filtered rows so the browser
    # can prepend them without losing the database order.
    running = list_active_requests(preview_id)
    recent_logs = _impl.list_logs(limit=200)
    new_logs = [
        log
        for log in reversed(recent_logs)
        if int(log.get("id") or 0) > safe_after_id
    ][:safe_limit]
    latest_id = max(
        [safe_after_id, *[int(log.get("id") or 0) for log in recent_logs]]
    )
    recovered = list_recovered_requests()
    # If the modal was open when the request completed, include the exact
    # terminal row even if it is outside this poll's incremental log page.
    selected_terminal = None
    if preview_id and not any(row["request_id"] == preview_id for row in running):
        selected_terminal = next((log for log in recent_logs if log.get("request_id") == preview_id), None)
        if selected_terminal is None:
            selected_terminal = next((log for log in recovered if log.get("request_id") == preview_id), None)
    return {
        "logs": new_logs,
        "running": running,
        "recovered": recovered,
        "latest_id": latest_id,
        "preview_terminal": selected_terminal,
    }


async def admin_logs_live(
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    preview_id: Optional[str] = Query(None, max_length=32),
) -> JSONResponse:
    return JSONResponse(
        list_logs_after_id(after_id=after_id, limit=limit, preview_id=preview_id if preview_id and re.fullmatch(r"[a-f0-9]{32}", preview_id) else None),
        headers={"Cache-Control": "no-store"},
    )


if not any(
    getattr(route, "path", None) == "/admin/logs/live"
    for route in app.router.routes
):
    app.add_api_route(
        "/admin/logs/live",
        admin_logs_live,
        methods=["GET"],
        dependencies=[Depends(_impl.verify_admin)],
        response_class=JSONResponse,
        include_in_schema=False,
    )


async def admin_logs_query(request: Request) -> JSONResponse:
    import request_logs_query as search
    try:
        q = search.parse(request.query_params)
    except (ValueError, OverflowError):
        return JSONResponse({"detail": "Invalid request-log filter"}, status_code=422)
    preview = request.query_params.get("preview_id", "")
    preview = preview if re.fullmatch(r"[a-f0-9]{32}", preview) else None
    active = list_active_requests(preview)
    recovered = list_recovered_requests()
    data = search.query(q, preview, choices=request.query_params.get("choices")=="1")
    data["running"] = [row for row in active if search.matches_tracked(row, q)]
    data["recovered"] = [row for row in recovered if search.matches_tracked(row, q)]
    data["preview_active"] = next((row for row in active if row["request_id"] == preview), None)
    if data["preview_active"]:
        data["preview_terminal"] = None
    elif data["preview_terminal"] is None:
        data["preview_terminal"] = next((row for row in recovered if row["request_id"] == preview), None)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


if not any(getattr(route,"path",None)=="/admin/logs/query" for route in app.router.routes):
    app.add_api_route("/admin/logs/query", admin_logs_query, methods=["GET"],
                      dependencies=[Depends(_impl.verify_admin)], include_in_schema=False)


_LIVE_LOGS_SCRIPT = r"""
<script id="aiproxy-live-logs">
(() => {
  const tableBody = document.querySelector('table tbody');
  if (!tableBody) return;

  let latestId = Math.max(
    0,
    ...Array.from(tableBody.querySelectorAll('tr[data-log-id]'))
      .map((row) => Number(row.dataset.logId || 0))
      .filter(Number.isFinite)
  );
  let failures = 0;
  let page=1, anchor=0, frozen=false, choicesLoaded=false, filters=new URLSearchParams(), revision=0, timer=null, inFlight=false;
  const form=document.getElementById('logFilters');
  function resetPoll() { revision++; failures=0; clearTimeout(timer); if (!inFlight) poll(); }
  form?.addEventListener('submit', event => { event.preventDefault(); filters=new URLSearchParams(new FormData(form)); for (const [k,v] of [...filters]) if (!v) filters.delete(k); page=1;anchor=0;frozen=false;resetPoll(); });
  form?.addEventListener('reset', () => { setTimeout(()=> { filters=new URLSearchParams();page=1;anchor=0;frozen=false;resetPoll(); },0); });
  document.getElementById('logPrev')?.addEventListener('click',()=> { if(page>1){page--;frozen=true;resetPoll();} });
  document.getElementById('logNext')?.addEventListener('click',()=> { page++;frozen=true;resetPoll(); });
  document.querySelectorAll('[data-log-sort]').forEach(button=>button.addEventListener('click',()=>{
    const sort=form.elements.namedItem('sort'), dir=form.elements.namedItem('dir');
    const chosen=button.dataset.logSort;dir.value=sort.value===chosen&&dir.value==='desc'?'asc':'desc';sort.value=chosen;form.requestSubmit();
  }));
  document.getElementById('logLatest')?.addEventListener('click',()=> {page=1;anchor=0;frozen=false;resetPoll();});

  let stopped = false;

  const header = document.querySelector('section > div:first-child');
  const status = document.createElement('div');
  status.id = 'liveLogsStatus';
  status.className = 'inline-flex items-center gap-2 rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1 text-xs font-semibold text-emerald-700';
  status.innerHTML = '<span class="h-2 w-2 rounded-full bg-emerald-500"></span><span>Live</span>';
  const headerRight = header?.querySelector(':scope > div:last-child');
  if (headerRight) {
    const wrapper = document.createElement('div');
    wrapper.className = 'flex flex-wrap items-center gap-2';
    headerRight.replaceWith(wrapper);
    wrapper.append(status, headerRight);
  }

  const escapeHtml = (value) => String(value ?? '').replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'
  })[char]);

  function setStatus(kind, text) {
    const styles = {
      live: ['border-emerald-200', 'bg-emerald-50', 'text-emerald-700', 'bg-emerald-500'],
      reconnecting: ['border-amber-200', 'bg-amber-50', 'text-amber-700', 'bg-amber-500'],
      paused: ['border-slate-200', 'bg-slate-50', 'text-slate-600', 'bg-slate-400'],
    };
    const selected = styles[kind] || styles.reconnecting;
    status.className = `inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-semibold ${selected[0]} ${selected[1]} ${selected[2]}`;
    status.innerHTML = `<span class="h-2 w-2 rounded-full ${selected[3]}"></span><span>${escapeHtml(text)}</span>`;
  }

  function statusMarkup(log) {
    const ok = Number(log.status_code) >= 200 && Number(log.status_code) < 300;
    if (log.running) return ['Running', 'wait'];
    if (log.status === 'tracking_interrupted') return ['Interrupted', 'wait'];
    if (log.stream_outcome === 'cancelled') return ['Cancelled', 'wait'];
    if (log.stream_outcome === 'interrupted') return ['Interrupted', 'wait'];
    return log.status_code == null ? ['Unknown','wait'] : ok ? ['Success', 'ok'] : ['Failed', 'error'];
  }

  function payloadId(log) {
    return String(log.running || log.status === 'tracking_interrupted' ? log.request_id || log.id : log.id);
  }

  function createRow(log) {
    const row = document.createElement('tr');
    const key = payloadId(log);
    if (log.running) {
      row.dataset.runningId = key;
      row.className = 'group cursor-pointer bg-amber-50/40 transition hover:bg-amber-50 focus-within:bg-amber-50';
    } else if (log.status === 'tracking_interrupted') {
      row.dataset.recoveredId = key;
      row.className = 'group cursor-pointer transition hover:bg-amber-50 focus-within:bg-amber-50';
    } else {
      row.dataset.logId = String(log.id);
      row.className = 'group cursor-pointer transition hover:bg-sky-50/70 focus-within:bg-sky-50';
    }
    row.setAttribute('role', 'button');
    row.tabIndex = 0;
    row.addEventListener('click', () => window.openLogModal(key));
    row.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        window.openLogModal(key);
      }
    });

    const date = String(log.created_at || log.started_at || '');
    const model = log.provider_model || log.requested_model || '—';
    const provider = log.provider_name || '—';
    const keyName = log.api_key_name || '—';
    const [label, tone] = statusMarkup(log);
    row.innerHTML = `
      <td class="tabular-nums"><time datetime="${escapeHtml(date)}" title="${escapeHtml(date)}"><span class="log-primary">${escapeHtml(date.slice(11, 16) || '—')}</span><span class="log-secondary">${escapeHtml(date.length >= 10 ? date.slice(8, 10) + '.' + date.slice(5, 7) + '.' : '')}</span></time></td>
      <td><span class="log-state log-state-${tone}">${label}</span><span class="log-secondary">${escapeHtml(log.type || 'LLM')}</span></td>
      <td title="${escapeHtml(keyName)}"><strong class="log-primary">${escapeHtml(keyName)}</strong></td>
      <td title="${escapeHtml(model + ' · ' + provider)}"><span class="log-primary">${escapeHtml(model)}</span><span class="log-secondary">${escapeHtml(provider)}</span></td>
      <td class="tabular-nums"><span class="log-primary">${escapeHtml(log.duration || '—')}</span><span class="log-secondary">${escapeHtml(log.first_response || '—')}</span></td>
      <td class="tabular-nums"><span class="log-primary">${escapeHtml([log.input_tokens,log.output_tokens,log.total_tokens].map(v=>v??'—').join(' / '))}</span><span class="log-secondary">${escapeHtml(log.token_source||'Unknown')}</span></td>
      <td><span class="log-primary text-slate-500" title="${escapeHtml(log.prompt || '')}">${escapeHtml(log.prompt || '—')}</span></td>`;
    return row;
  }

  function storePayload(log) {
    const key = payloadId(log);
    let node = document.getElementById(`log-json-${key}`);
    if (!node) {
      node = document.createElement('script');
      node.type = 'application/json';
      node.id = `log-json-${key}`;
      document.body.appendChild(node);
    }
    node.textContent = JSON.stringify(log.modal_payload || log);
  }

  function updateCount(total) {
    const completed = tableBody.querySelectorAll('tr[data-log-id]').length;
    const running = tableBody.querySelectorAll('tr[data-running-id]').length;
    const recovered = tableBody.querySelectorAll('tr[data-recovered-id]').length;
    const badge = document.getElementById('recentLogCount');
    if (badge) {
      badge.textContent = `${total ?? completed} matching calls`
        + (running ? ` · ${running} running` : '')
        + (recovered ? ` · ${recovered} interrupted tracking` : '');
    }
  }

  function syncCompleted(logs) {
    const keys=new Set(logs.map(log=>String(log.id)));
    for (const row of tableBody.querySelectorAll('tr[data-log-id]')) if (!keys.has(row.dataset.logId)) {
      document.getElementById('log-json-'+row.dataset.logId)?.remove(); row.remove();
    }
    tableBody.querySelector('tr:not([data-log-id]):not([data-running-id]):not([data-recovered-id])')?.remove();
    let previous=null;
    for (const log of logs) {
      let row=tableBody.querySelector('tr[data-log-id="'+Number(log.id)+'"]');
      const fresh=createRow(log);
      if (!row || row.cells.length!==fresh.cells.length) { row?.remove();row=fresh; }
      else for(let i=0;i<row.cells.length;i++) if(row.cells[i].innerHTML!==fresh.cells[i].innerHTML) row.cells[i].innerHTML=fresh.cells[i].innerHTML;
      const expected=previous?previous.nextElementSibling:tableBody.querySelector('tr[data-log-id]');
      if(row!==expected) tableBody.insertBefore(row,expected||null);
      previous=row;storePayload(log);
    }
  }

  function syncRecovered(logs) {
    const keys = new Set((logs || []).map(payloadId));
    for (const row of Array.from(tableBody.querySelectorAll('tr[data-recovered-id]'))) {
      if (!keys.has(row.dataset.recoveredId)) {
        document.getElementById(`log-json-${row.dataset.recoveredId}`)?.remove();
        row.remove();
      }
    }
    for (const log of (logs || [])) {
      const key = payloadId(log);
      const current = Array.from(tableBody.querySelectorAll('tr[data-recovered-id]'))
        .find(row => row.dataset.recoveredId === key);
      if (current) continue;
      tableBody.querySelector('tr:not([data-log-id]):not([data-running-id]):not([data-recovered-id])')?.remove();
      tableBody.append(createRow(log));
      storePayload(log);
    }
  }

  function syncRunning(logs) {
    const activeKeys = new Set((logs || []).map(payloadId));

    for (const row of Array.from(tableBody.querySelectorAll('tr[data-running-id]'))) {
      if (!activeKeys.has(row.dataset.runningId)) {
        document.getElementById(`log-json-${row.dataset.runningId}`)?.remove();
        row.remove();
      }
    }

    for (const log of [...(logs || [])].reverse()) {
      const key = payloadId(log);
      const current = Array.from(tableBody.querySelectorAll('tr[data-running-id]'))
        .find((row) => row.dataset.runningId === key);
      tableBody.querySelector('tr:not([data-log-id]):not([data-running-id]):not([data-recovered-id])')?.remove();
      const row = createRow(log);
      // Keep the live row's DOM identity: replacing it every second could
      // interrupt a click or keyboard focus just as the user opens details.
      if (current) {
        const cells = current.cells;
        for (let i=0; i<cells.length; i++) {
          const updated = row.cells[i];
          if (cells[i].innerHTML !== updated.innerHTML) cells[i].innerHTML = updated.innerHTML;
          if (cells[i].title !== updated.title) cells[i].title = updated.title;
        }
      } else {
        tableBody.prepend(row);
      }
      storePayload(log);
    }
    updateCount();
  }

  async function poll() {
    if (stopped || inFlight) return;
    if (document.hidden) {
      setStatus('paused', 'Paused');
      timer=window.setTimeout(poll, 1500);
      return;
    }

    inFlight=true; const version=revision;
    try {
      const previewId = window.openLogPreviewId?.() || null;
      const params=new URLSearchParams(filters);params.set('page',page);if(frozen&&anchor) params.set('anchor_id',anchor);if(!choicesLoaded)params.set('choices','1');if(previewId)params.set('preview_id',previewId);
      const response = await fetch('/admin/logs/query?'+params, {
        cache: 'no-store',
        credentials: 'same-origin',
        headers: {'Accept': 'application/json'},
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if(version!==revision) return;
      page=data.page;anchor=data.anchor_id;syncCompleted(data.logs||[]);
      if(!choicesLoaded && data.options){
        for(const [key, values] of Object.entries(data.options)) {
          const list=document.getElementById('log-options-'+key);
          if(list) list.replaceChildren(...values.map(value=>{const el=document.createElement('option');el.value=value;return el;}));
        }
        choicesLoaded=true;
      }
      const last=Math.max(1,Math.ceil(data.total/data.page_size));
      document.getElementById('logPage').textContent='Page '+page+' of '+last;
      document.getElementById('logPrev').disabled=page<=1;
      document.getElementById('logNext').disabled=page>=last;
      const running = data.running || [];
      syncRunning(running);
      syncRecovered(data.recovered || []);
      window.refreshOpenLogModal?.(data.preview_active ? [...running.filter(r=>r.request_id!==previewId),data.preview_active] : running, data.logs || [], data.recovered || [], previewId, data.preview_terminal);
      if (!tableBody.querySelector('tr')) {
        const empty=tableBody.insertRow();const cell=empty.insertCell();cell.colSpan=7;cell.textContent='No matching requests.';cell.className='py-10 text-center text-slate-500';
      }
      updateCount(data.total);
      failures = 0;
      setStatus('live', running.length ? `Live · ${running.length} running` : 'Live');
    } catch (error) {
      failures += 1;
      setStatus('reconnecting', failures > 1 ? 'Reconnecting' : 'Retrying');
      console.warn('Live log update failed', error);
    } finally {
      inFlight=false;
      const delay = version!==revision ? 0 : failures ? Math.min(1000 * (2 ** failures), 15000) : 1000;
      timer=window.setTimeout(poll,delay);
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) setStatus('reconnecting', 'Connecting');
  });
  window.addEventListener('beforeunload', () => { stopped = true; });
  poll();
})();
</script>
"""


class ActiveRequestMiddleware:
    """Track the whole ASGI call, including an unstarted or cancelled response.

    The old BaseHTTPMiddleware iterator wrapper could miss cancellation before
    an iterator began. ASGI finally covers dispatch, streaming and disconnect.
    """

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if not (
            scope["type"] == "http" and scope["method"].upper() == "POST"
            and scope["path"] in ("/v1/chat/completions", "/admin/playground/stream")
        ):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        admin = scope["path"] == "/admin/playground/stream"
        # Multipart bodies must be parsed by the authenticated endpoint, not
        # duplicated or interpreted by middleware before auth/validation.
        body = b"" if admin else await request.body()
        replayed = False
        response_completed = False
        active_id: Optional[str] = None
        heartbeat = None
        preview = None
        preview_task = None

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        def activate(payload, target=None):
            nonlocal active_id, heartbeat
            if active_id:
                return
            try:
                active_id = start_active_request(
                    payload, "" if admin else request.headers.get("Authorization", ""),
                    admin_target=target,
                )
                request.state.active_tracking_id = active_id
                heartbeat = asyncio.create_task(_heartbeat(active_id))
            except Exception:
                logger.warning("Could not start active-request tracking")

        if admin:
            # Only admin_playground_stream calls this after its auth dependency,
            # same-origin and payload/target validations pass.
            request.state.activate_admin_playground_tracking = activate
        else:
            try:
                payload = json.loads(body) if body else {}
                if isinstance(payload, dict) and payload.get("background") is not True:
                    activate(payload)
            except Exception:
                logger.warning("Could not start active-request tracking")

        async def tracked_send(message):
            nonlocal response_completed, preview, preview_task
            if message["type"] == "http.response.start" and active_id and message.get("status") == 200:
                headers = MutableHeaders(scope=message)
                if "text/event-stream" in headers.get("content-type", "").lower():
                    preview = AssistantTextPreview()
                    preview_task = asyncio.create_task(flush_active_preview(active_id, preview))
            if (
                message["type"] == "http.response.start"
                and request.headers.get("x-simpleai-diagnostics") == "reasoning"
            ):
                headers = MutableHeaders(scope=message)
                request_id = getattr(request.state, "reasoning_request_id", None)
                if request_id:
                    headers["X-Request-ID"] = request_id
                sent = getattr(request.state, "reasoning_sent_effort", None)
                if message["status"] == 200 and sent:
                    headers["X-SimpleAI-Reasoning-Effort"] = sent
            await send(message)
            if message["type"] == "http.response.body":
                if preview is not None:
                    try:
                        preview.feed(message.get("body", b""))
                    except Exception:
                        preview.disabled = True
                if not message.get("more_body", False):
                    response_completed = True

        interrupted = None
        try:
            await self.app(scope, receive if admin else replay_receive, tracked_send)
        except asyncio.CancelledError:
            interrupted = "Request task cancelled before a terminal result was confirmed."
            raise
        except BaseException:
            interrupted = "Request handling ended with an exception; terminal result unconfirmed."
            raise
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
            if preview_task is not None:
                preview_task.cancel()
            if response_completed:
                # A background cleanup exception after the last body byte does
                # not invalidate a response that has already been delivered.
                interrupted = None
            elif interrupted is None:
                interrupted = "Response ended before delivery completed; terminal result unconfirmed."
            if active_id:
                try:
                    finish_active_request(active_id, interrupted)
                except Exception:
                    # No masking of a valid response or the original exception;
                    # the lease will expire if this cleanup cannot be recorded.
                    logger.warning("Could not finalize active-request tracking")


app.add_middleware(ActiveRequestMiddleware)


@app.middleware("http")
async def inject_live_logs_client(request: Request, call_next: Any) -> Response:
    response = await call_next(request)
    if request.url.path != "/admin/logs":
        return response
    if "text/html" not in response.headers.get("content-type", "").lower():
        return response

    body = b"".join([chunk async for chunk in response.body_iterator])
    html = body.decode("utf-8", errors="replace")
    if "id=\"aiproxy-live-logs\"" not in html:
        html = html.replace("</body>", _LIVE_LOGS_SCRIPT + "\n</body>")

    headers = dict(response.headers)
    headers.pop("content-length", None)
    return HTMLResponse(
        content=html,
        status_code=response.status_code,
        headers=headers,
    )
