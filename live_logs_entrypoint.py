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
                recovery_reason TEXT
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(ActiveRequests)")}
        for name, kind in (
            ("lease_expires_at", "REAL"),
            ("recovered_at", "TEXT"),
            ("recovery_reason", "TEXT"),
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
                lease_expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                time.time() + LEASE_SECONDS,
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
                "UPDATE ActiveRequests SET recovered_at = ?, recovery_reason = ? "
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
                    "UPDATE ActiveRequests SET recovered_at = ?, recovery_reason = ? "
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


def list_active_requests() -> list[dict[str, Any]]:
    """Return a fresh snapshot of live, not orphaned, request markers."""
    recover_active_requests()
    with _impl.get_db_connection() as conn:
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT request_id, api_key_name, api_key_hash, requested_model,
                       provider_name, provider_model, started_at, prompt, created_at
                FROM ActiveRequests
                WHERE recovered_at IS NULL AND (
                    lease_expires_at > ?
                    OR (lease_expires_at IS NULL AND started_at > ?)
                )
                ORDER BY started_at DESC
                """,
                (time.time(), _legacy_cutoff(datetime.utcnow())),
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
                "output": "",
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
                   recovered_at, recovery_reason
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


def list_logs_after_id(after_id: int = 0, limit: int = 100) -> dict[str, Any]:
    """Return newly completed logs and a snapshot of running requests."""
    safe_after_id = max(int(after_id), 0)
    safe_limit = min(max(int(limit), 1), 200)

    # list_logs returns newest-first. Reverse the filtered rows so the browser
    # can prepend them without losing the database order.
    running = list_active_requests()
    recent_logs = _impl.list_logs(limit=200)
    new_logs = [
        log
        for log in reversed(recent_logs)
        if int(log.get("id") or 0) > safe_after_id
    ][:safe_limit]
    latest_id = max(
        [safe_after_id, *[int(log.get("id") or 0) for log in recent_logs]]
    )
    return {
        "logs": new_logs,
        "running": running,
        "recovered": list_recovered_requests(),
        "latest_id": latest_id,
    }


async def admin_logs_live(
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
) -> JSONResponse:
    return JSONResponse(
        list_logs_after_id(after_id=after_id, limit=limit),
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
    return ok ? ['Success', 'ok'] : ['Failed', 'error'];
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

  function updateCount() {
    const completed = tableBody.querySelectorAll('tr[data-log-id]').length;
    const running = tableBody.querySelectorAll('tr[data-running-id]').length;
    const recovered = tableBody.querySelectorAll('tr[data-recovered-id]').length;
    const badge = document.getElementById('recentLogCount');
    if (badge) {
      badge.textContent = `${completed} recent calls`
        + (running ? ` · ${running} running` : '')
        + (recovered ? ` · ${recovered} interrupted tracking` : '');
    }
  }

  function addLog(log) {
    if (!log || !log.id || document.querySelector(`tr[data-log-id="${Number(log.id)}"]`)) return;
    tableBody.querySelector('tr:not([data-log-id]):not([data-running-id]):not([data-recovered-id])')?.remove();
    tableBody.prepend(createRow(log));
    storePayload(log);

    const rows = Array.from(tableBody.querySelectorAll('tr[data-log-id]'));
    for (const oldRow of rows.slice(200)) {
      document.getElementById(`log-json-log-${oldRow.dataset.logId}`)?.remove();
      document.getElementById(`log-json-${oldRow.dataset.logId}`)?.remove();
      oldRow.remove();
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
      const wasFocused = current === document.activeElement;
      current?.remove();
      tableBody.querySelector('tr:not([data-log-id]):not([data-running-id]):not([data-recovered-id])')?.remove();
      const row = createRow(log);
      tableBody.prepend(row);
      if (wasFocused) row.focus({preventScroll: true});
      storePayload(log);
    }
    updateCount();
  }

  async function poll() {
    if (stopped) return;
    if (document.hidden) {
      setStatus('paused', 'Paused');
      window.setTimeout(poll, 1500);
      return;
    }

    try {
      const response = await fetch(`/admin/logs/live?after_id=${latestId}&limit=100`, {
        cache: 'no-store',
        credentials: 'same-origin',
        headers: {'Accept': 'application/json'},
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      for (const log of data.logs || []) addLog(log);
      latestId = Math.max(latestId, Number(data.latest_id || 0));
      const running = data.running || [];
      syncRunning(running);
      syncRecovered(data.recovered || []);
      updateCount();
      failures = 0;
      setStatus('live', running.length ? `Live · ${running.length} running` : 'Live');
    } catch (error) {
      failures += 1;
      setStatus('reconnecting', failures > 1 ? 'Reconnecting' : 'Retrying');
      console.warn('Live log update failed', error);
    }

    const delay = failures ? Math.min(1000 * (2 ** failures), 15000) : 1000;
    window.setTimeout(poll, delay);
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
            nonlocal response_completed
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
            if message["type"] == "http.response.body" and not message.get("more_body", False):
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
